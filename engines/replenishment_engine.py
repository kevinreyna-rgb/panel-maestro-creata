"""Motor de Resurtido con D2, 4 filtros de exhibición, 7 ajustes ordenados y `how_calculated` (PM Sec. 9.3, 16, 17).

Implementa:
- Tiempo de entrega: `measured_lead_time_days` del proveedor si existe; si no, `production_days`
  del producto + `freight_days` del proveedor (con valores por defecto marcados como "sin certificar").
- `Disponible hoy` según parámetro `sell_from_store` (No en Salas/Comedores/Recámaras; Sí en demás).
- `Por llegar para inventario` respetando **D2** (`exclude_po_overdue_enabled` y `exclude_po_overdue_days=90`):
  órdenes vencidas > 90 días NO cuentan en `Por llegar para inventario` ni `Total para vender`, pero
  quedan expuestas para alerta roja `Orden vencida más de 90 días`.
- `Total para vender` = `Disponible hoy + Por llegar para inventario`.
- Stock de exhibición con los **4 filtros en orden** (PM Sec. 16 p. 27).
- Reglas simplificadas mín/máx en categorías configuradas (`simplified_min_max_categories`).
- Herencia de producto nuevo/sustituto (60 días del sustituido o mediana de subcategoría).
- Los **7 ajustes ordenados**:
  1. Mover antes de comprar (>30d de venta propia en bodega de tienda)
  2. Redondeo a mínimo y múltiplo del proveedor
  3. Sets amarrados en proporción y modulares en configuraciones completas
  4. Estatus (`Rezagado`/`Outlet`/`Baja`/`Bajo pedido` = 0; `Sustituto` = 0 si hay stock anterior; `Prueba` = exhibición)
  5. Sobrestock (>120d cobertura física -> 0 + alerta pausar/cancelar orden abierta)
  6. Tope de presupuesto (delegado a `budget_engine.apply_budget_cap` con Regla 17.1 y excepción Top)
  7. Consolidación por proveedor en MXN y CBM, con aviso si importado no completa contenedor
- Diccionario detallado `how_calculated` para la vista `"Cómo se calculó"`.
"""

from __future__ import annotations

import math
import sqlite3
from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Dict, List, Optional

from db import rows_to_dicts
from engines import (
    NO_REORDER_CATEGORIES,
    ParamResolver,
    _is_field_certified,
    compute_product_costs,
    get_as_of_date,
    is_store_warehouse_reliable,
    parse_date,
)
from engines.budget_engine import apply_budget_cap
from engines.category_engine import resolve_product_category

NO_REORDER_STATUSES = {"Rezagado", "Outlet", "Baja", "Bajo pedido", "Candidato", "Sin definir"}


def _promotion_cycle_label(target_dt: date, params: ParamResolver) -> str:
    """Devuelve el ciclo comercial (día 26 al 25) vigente en una fecha estimada de llegada."""
    start_day = int(params("promo_cycle_start_day"))
    end_day = int(params("promo_cycle_end_day"))
    months_es = ["Ene", "Feb", "Mar", "Abr", "May", "Jun", "Jul", "Ago", "Sep", "Oct", "Nov", "Dic"]
    if target_dt.day >= start_day:
        m1 = target_dt.month
        y1 = target_dt.year
        m2 = 1 if m1 == 12 else m1 + 1
        y2 = y1 + 1 if m1 == 12 else y1
    else:
        m2 = target_dt.month
        y2 = target_dt.year
        m1 = 12 if m2 == 1 else m2 - 1
        y1 = y2 - 1 if m2 == 1 else y2
    return f"Ciclo {start_day} {months_es[m1 - 1]} – {end_day} {months_es[m2 - 1]} {y2}"


def compute_replenishment_engine(
    conn: sqlite3.Connection,
    params: ParamResolver,
    sales_result: Dict[str, Any],
    exh_state: Dict[str, Any],
    budget_result: Dict[str, Any],
    *,
    commercial_labels_by_prod: Optional[Dict[int, str]] = None,
    as_of: Optional[date] = None,
    shared_data: Optional[Dict[str, Any]] = None,
    include_how_calculated: bool = True,
) -> Dict[str, Any]:
    """Ejecuta el motor de inventario disponible, por llegar (D2) y resurtido con los 7 ajustes."""
    as_of = as_of or get_as_of_date(conn)
    days_per_month = float(params("days_per_month"))
    commercial_labels_by_prod = commercial_labels_by_prod or {}
    sd = shared_data or {}

    products = sd.get("products") if "products" in sd else rows_to_dicts(conn.execute("SELECT * FROM products WHERE archived = 0").fetchall())
    products_by_id = sd.get("products_by_id") if "products_by_id" in sd else {p["id"]: p for p in products}
    suppliers = sd.get("suppliers") if "suppliers" in sd else {s["id"]: s for s in rows_to_dicts(conn.execute("SELECT * FROM suppliers").fetchall())}
    stores = (
        {s["id"]: s for s in sd["stores"]}
        if "stores" in sd
        else {s["id"]: s for s in rows_to_dicts(conn.execute("SELECT * FROM stores WHERE active = 1").fetchall())}
    )
    locations = sd.get("locations") if "locations" in sd else rows_to_dicts(conn.execute("SELECT * FROM locations WHERE active = 1").fetchall())
    locs_by_id = {l["id"]: l for l in locations}
    inv_rows = sd.get("inv_rows") if "inv_rows" in sd else rows_to_dicts(conn.execute("SELECT * FROM inventory_balances").fetchall())
    set_memberships = sd.get("set_memberships") if "set_memberships" in sd else rows_to_dicts(conn.execute("SELECT * FROM product_set_memberships").fetchall())

    # 1. Inventario por ubicación (físico, apartado, disponible)
    inv_breakdown: Dict[int, Dict[str, Any]] = {}
    for p in products:
        inv_breakdown[p["id"]] = {
            "cedis_physical": 0.0,
            "cedis_reserved": 0.0,
            "cedis_available": 0.0,
            "store_floor_total": 0.0,
            "store_warehouse_total": 0.0,
            "store_warehouse_avail_total": 0.0,
            "store_floor_avail_total": 0.0,
            "store_total_physical": 0.0,
            "reserved_total": 0.0,
            "rezagados": 0.0,
            "reparaciones": 0.0,
            "outlet": 0.0,
            "incompletos": 0.0,
            "by_location": [],
            "by_store_warehouse_avail": defaultdict(float),
            "by_store_floor_physical": defaultdict(float),
        }

    for inv in inv_rows:
        pid = inv["product_id"]
        if pid not in inv_breakdown:
            continue
        loc = locs_by_id.get(inv["location_id"])
        if not loc:
            continue
        phys = float(inv["qty_physical"] or 0.0)
        resv = float(inv["qty_reserved"] or 0.0)
        avail = max(0.0, phys - resv)
        ltype = loc["location_type"]
        b = inv_breakdown[pid]

        if phys > 0 or resv > 0:
            b["by_location"].append({
                "location_id": loc["id"],
                "location_code": loc["code"],
                "location_name": loc["name"],
                "location_type": ltype,
                "store_id": loc["store_id"],
                "qty_physical": int(round(phys)),
                "qty_reserved": int(round(resv)),
                "qty_available": int(round(avail)),
            })

        if ltype == "cedis":
            b["cedis_physical"] += phys
            b["cedis_reserved"] += resv
            b["cedis_available"] += avail
            b["reserved_total"] += resv
        elif ltype == "store_floor":
            b["store_floor_total"] += phys
            b["store_floor_avail_total"] += avail
            b["store_total_physical"] += phys
            b["reserved_total"] += resv
            if loc["store_id"]:
                b["by_store_floor_physical"][loc["store_id"]] += phys
        elif ltype == "store_warehouse":
            b["store_warehouse_total"] += phys
            b["store_warehouse_avail_total"] += avail
            b["store_total_physical"] += phys
            b["reserved_total"] += resv
            if loc["store_id"]:
                b["by_store_warehouse_avail"][loc["store_id"]] += avail
        elif ltype in ("rezagados", "reparaciones", "outlet", "incompletos"):
            b[ltype] += phys

    # 2. Órdenes abiertas por producto (aplicando D2!)
    exclude_90_enabled = bool(params("exclude_po_overdue_enabled"))
    exclude_90_days = int(params("exclude_po_overdue_days"))
    overdue_eta_days = int(params("overdue_po_estimated_eta_days"))
    arrival_horizon_days = int(params("arrival_alert_horizon_days"))

    po_lines = (
        sd["open_po_lines"]
        if "open_po_lines" in sd
        else rows_to_dicts(
            conn.execute(
                """
                SELECT pol.*, po.po_number, po.supplier_id, po.order_date, po.original_promised_date,
                       po.current_promised_date, po.status AS po_status,
                       po.is_for_customer_order AS po_for_customer, s.name AS supplier_name
                FROM purchase_order_lines pol
                JOIN purchase_orders po ON po.id = pol.po_id
                JOIN suppliers s ON s.id = po.supplier_id
                WHERE po.status IN ('draft', 'open', 'partial') AND pol.line_status IN ('open', 'partial')
                ORDER BY po.current_promised_date ASC
                """
            ).fetchall()
        )
    )

    po_info_by_prod: Dict[int, Dict[str, Any]] = {}
    all_overdue_orders: List[Dict[str, Any]] = []
    upcoming_arrivals_15d: List[Dict[str, Any]] = []

    for p in products:
        po_info_by_prod[p["id"]] = {
            "incoming_for_inventory": 0.0,
            "incoming_for_customer": 0.0,
            "overdue_90_qty": 0.0,
            "has_overdue_po": False,
            "has_overdue_po_90d": False,
            "next_arrival_date": None,
            "next_arrival_days": None,
            "open_orders": [],
            "excluded_overdue_90_orders": [],
        }

    for pol in po_lines:
        pid = pol["product_id"]
        if pid not in po_info_by_prod:
            continue
        rem = max(0.0, float(pol["qty_ordered"] or 0.0) - float(pol["qty_received"] or 0.0))
        if rem <= 0:
            continue
        prom_dt = parse_date(pol["current_promised_date"])
        days_over = (as_of - prom_dt).days if prom_dt else 0
        is_overdue = days_over > 0
        is_over_90 = days_over > exclude_90_days
        is_for_cust = bool(pol["po_for_customer"] or pol["is_for_customer_order"])
        est_eta = (as_of + timedelta(days=overdue_eta_days)) if is_overdue else (prom_dt or (as_of + timedelta(days=30)))
        days_to_eta = max(0, (est_eta - as_of).days)

        order_entry = {
            "po_id": pol["po_id"],
            "po_line_id": pol["id"],
            "po_number": pol["po_number"],
            "supplier_id": pol["supplier_id"],
            "supplier_name": pol["supplier_name"],
            "product_id": pid,
            "sku": products_by_id[pid]["sku"],
            "product_name": products_by_id[pid]["name"],
            "qty_ordered": int(round(float(pol["qty_ordered"] or 0.0))),
            "qty_received": int(round(float(pol["qty_received"] or 0.0))),
            "qty_pending": int(round(rem)),
            "unit_cost": float(pol["unit_cost"] or 0.0),
            "order_date": pol["order_date"],
            "original_promised_date": pol["original_promised_date"],
            "expected_date": pol["current_promised_date"],
            "estimated_eta": est_eta.isoformat(),
            "days_overdue": max(0, days_over),
            "is_overdue": is_overdue,
            "over_90_days": is_over_90,
            "is_for_customer_order": is_for_cust,
            "for_exhibition": bool(pol["for_exhibition"]),
            "target_store_id": pol["target_store_id"],
            "excluded_by_d2": bool(exclude_90_enabled and is_over_90 and not is_for_cust),
            "promo_cycle_at_arrival": _promotion_cycle_label(est_eta, params),
            "actions": ["Cancelar orden", "Exigir fecha al proveedor"] if is_overdue else [],
        }

        info = po_info_by_prod[pid]
        info["open_orders"].append(order_entry)

        if is_overdue:
            all_overdue_orders.append(order_entry)

        if is_for_cust:
            info["incoming_for_customer"] += rem
            continue

        # Regla D2 confirmada por el usuario
        if exclude_90_enabled and is_over_90:
            info["has_overdue_po_90d"] = True
            info["has_overdue_po"] = True
            info["overdue_90_qty"] += rem
            info["excluded_overdue_90_orders"].append(order_entry)
            continue

        if is_overdue:
            info["has_overdue_po"] = True
        if is_over_90:
            info["has_overdue_po_90d"] = True

        info["incoming_for_inventory"] += rem
        if info["next_arrival_date"] is None or est_eta.isoformat() < info["next_arrival_date"]:
            info["next_arrival_date"] = est_eta.isoformat()
            info["next_arrival_days"] = days_to_eta

        if not is_overdue and 0 <= days_to_eta <= arrival_horizon_days:
            upcoming_arrivals_15d.append(order_entry)

    # 3. Construir sets (incluyendo product_set_memberships y products.set_number)
    sets_map: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    seen_set_pairs = set()
    for sm in set_memberships:
        if sm["product_id"] in products_by_id:
            sets_map[sm["set_number"]].append({
                "product_id": sm["product_id"],
                "role": sm["role"],
                "qty_per_set": max(1, int(sm["qty_per_set"] or 1)),
            })
            seen_set_pairs.add((sm["set_number"], sm["product_id"]))
    for p in products:
        if p.get("set_number") and (p["set_number"], p["id"]) not in seen_set_pairs:
            sets_map[p["set_number"]].append({
                "product_id": p["id"],
                "role": p.get("set_role") or "",
                "qty_per_set": max(1, int(p.get("set_qty_per_set") or 1)),
            })

    # 4. Cálculo base por producto (antes de ajustes 3 y 6)
    sales_by_prod = sales_result["by_product"]
    subcats = sales_result["subcategories"]
    simplified_cats = set(params("simplified_min_max_categories") or [])
    overstock_days = int(params("overstock_days"))
    surplus_days = int(params("store_surplus_transfer_days"))
    new_inh_days = int(params("new_product_inheritance_days"))
    healthy_ratio_pct = float(params("healthy_rotation_sales_ratio_pct"))
    healthy_win_days = int(params("healthy_rotation_window_days"))
    boost_pct = float(params("commercial_analysis_stock_boost_pct"))
    damp_pct = float(params("commercial_analysis_discount_damp_pct"))

    repl_by_prod: Dict[int, Dict[str, Any]] = {}

    for p in products:
        pid = p["id"]
        cat = p["category"]
        status = p["status"]
        sup = suppliers.get(p["supplier_id"], {"name": "", "origin": "nacional"})
        sup_name = sup.get("name", "")
        ccat = resolve_product_category({**p, "supplier_type": sup.get("supplier_type")})
        costs = compute_product_costs(p, sup, params)
        s_info = sales_by_prod.get(pid, {})
        inv_b = inv_breakdown[pid]
        po_b = po_info_by_prod[pid]

        # Validación de datos obligatorios vs datos por defecto sin certificar (PM Sec. 13 p. 18)
        missing_required: List[str] = []
        if float(p.get("cost") or 0.0) <= 0:
            missing_required.append("costo")
        if not cat:
            missing_required.append("categoría")
        if status in ("Sin definir", "") and not p.get("creata_category"):
            missing_required.append("estatus")
        allowed_map = exh_state["allowed_by_product"].get(pid, {})
        if (
            not any(a["allowed"] for a in allowed_map.values())
            and status not in ("Bajo pedido", "Baja", "Outlet", "Candidato")
            and ccat not in ("SPEC", "PROJECT", "TALLER", "SERV", "ARCHIVADO", "NEW")
        ):
            missing_required.append("tiendas permitidas")
        if not p.get("onboarding_approved"):
            missing_required.append("aprobación de alta")

        uncertified_fields: List[str] = []
        if costs["freight_pct_uncertified"]:
            uncertified_fields.append("porcentaje de flete")

        # Tiempo de entrega (real medido si existe; si no, días producto -> respaldo proveedor -> default + flete proveedor)
        default_prod_d = int(params("default_production_days", category=cat, supplier=sup_name))
        if p.get("production_days") is not None:
            prod_days = int(p["production_days"])
            if not _is_field_certified(p.get("certified_fields_json"), "production_days"):
                uncertified_fields.append("días de producción")
        elif sup.get("production_days_backup") is not None:
            prod_days = int(sup["production_days_backup"])
            uncertified_fields.append("días de producción")
        else:
            prod_days = default_prod_d
            uncertified_fields.append("días de producción")

        origin = sup.get("origin") or "nacional"
        default_fd = int(
            params("default_freight_days_importado" if origin == "importado" else "default_freight_days_nacional",
                   category=cat, supplier=sup_name)
        )
        if sup.get("freight_days") is not None:
            freight_days = int(sup["freight_days"])
            if sup.get("freight_certified") == 0 or not _is_field_certified(sup.get("certified_fields_json"), "freight_days"):
                uncertified_fields.append("días de flete")
        else:
            freight_days = default_fd
            uncertified_fields.append("días de flete")

        if sup.get("measured_lead_time_days") is not None and float(sup["measured_lead_time_days"]) > 0:
            lead_time_days = int(round(float(sup["measured_lead_time_days"])))
            lead_time_source = "real_medido"
        else:
            lead_time_days = prod_days + freight_days
            lead_time_source = "produccion_mas_flete"

        # CBM por pieza
        default_cbm = float(params("default_cbm_per_piece", category=cat))
        if p.get("cbm") is not None and float(p["cbm"]) > 0:
            cbm_unit = float(p["cbm"])
            if not _is_field_certified(p.get("certified_fields_json"), "cbm"):
                uncertified_fields.append("CBM")
        else:
            cbm_unit = default_cbm
            uncertified_fields.append("CBM")

        if not _is_field_certified(p.get("certified_fields_json"), "min_order_qty"):
            uncertified_fields.append("mínimo de compra")

        # Regla por categoría "se vende desde tienda" + parámetro por tienda "Bodega de tienda confiable" (Sec. 2)
        sell_from_store = bool(params("sell_from_store", category=cat))
        reliable_wh_avail = sum(
            float(q)
            for sid_w, q in inv_b["by_store_warehouse_avail"].items()
            if q > 0 and is_store_warehouse_reliable(params, (stores.get(sid_w) or {}).get("code"))
        )
        if sell_from_store:
            available_today = inv_b["cedis_available"] + inv_b["store_warehouse_avail_total"] + inv_b["store_floor_avail_total"]
        else:
            available_today = inv_b["cedis_available"] + reliable_wh_avail

        incoming_inv = po_b["incoming_for_inventory"]
        total_to_sell = available_today + incoming_inv

        # Demanda mensual base + herencia para productos nuevos/sustitutos
        monthly_demand = float(s_info.get("weighted_monthly_demand") or 0.0)
        demand_source = "propia_modelo"
        first_dt = parse_date(p.get("first_exhibition_date"))
        age_days = (as_of - first_dt).days if first_dt else 0
        rep_id = p.get("replaces_product_id")
        if rep_id and rep_id in sales_by_prod and (age_days <= new_inh_days or monthly_demand <= 0):
            inherited = float(sales_by_prod[rep_id].get("weighted_monthly_demand") or 0.0)
            if inherited > 0:
                monthly_demand = inherited
                demand_source = f"heredada_sustituido:{products_by_id[rep_id]['sku']}"
        elif monthly_demand <= 0 and ccat in ("TOP", "EXMAE") and age_days <= new_inh_days:
            sc_med = (subcats.get(p.get("top_subcategory_id")) or {}).get("median_monthly_demand", 0.0)
            if sc_med > 0:
                monthly_demand = float(sc_med)
                demand_source = "mediana_subcategoria"

        # Ajuste estacional según el mes de llegada (hoy + lead_time_days)
        arrival_dt = as_of + timedelta(days=lead_time_days)
        cat_seas = sales_result.get("category_seasonality", {}).get(cat) or sales_result.get("global_seasonality", {})
        seasonality_idx = float(cat_seas.get(arrival_dt.month, 1.0))
        monthly_adjusted = monthly_demand * seasonality_idx

        # Retroalimentación de Análisis comercial (PM Sec. 9.8)
        comm_label = commercial_labels_by_prod.get(pid)
        comm_adj_note = None
        if comm_label == "Limitado por existencia":
            monthly_adjusted *= (1.0 + boost_pct / 100.0)
            comm_adj_note = f"+{boost_pct:.0f}% por Limitado por existencia"
        elif comm_label == "Depende del descuento":
            monthly_adjusted *= max(0.0, 1.0 - damp_pct / 100.0)
            comm_adj_note = f"-{damp_pct:.0f}% por Depende del descuento"

        internal_daily_adj = monthly_adjusted / days_per_month if days_per_month > 0 else 0.0

        # Cobertura en meses (1 decimal; None = infinita si sin venta)
        if monthly_adjusted > 0:
            coverage_months: Optional[float] = round(available_today / monthly_adjusted, 1)
            coverage_days = (available_today / internal_daily_adj) if internal_daily_adj > 0 else 9999.0
        else:
            coverage_months = None
            coverage_days = None

        # Rotación sana (PM Sec. 16 p. 23): cobertura <= 120d y venta 90d >= 70% esperada
        expected_90d = internal_daily_adj * healthy_win_days
        u_90d = float(s_info.get("units_90d_demand") or 0.0)
        is_healthy_rotation = (
            coverage_days is not None
            and coverage_days <= overstock_days
            and (expected_90d <= 0 or (u_90d / expected_90d * 100.0) >= healthy_ratio_pct)
        )
        next_arr_horizon = po_b["next_arrival_days"] if po_b["next_arrival_days"] is not None else lead_time_days
        will_stockout_before_arrival = (
            monthly_adjusted > 0
            and (available_today <= 0 or (coverage_days is not None and coverage_days < next_arr_horizon))
        )

        # Stock de exhibición DOC 4 Sec. 5.7:
        # - TOP y EXMAE: exhibición obligatoria (con los 4 filtros cuando sell_from_store=False)
        # - LINE: solo por cobertura, 0 compra por exhibición
        # - NEW, DESCON, SPEC, PROJECT, TALLER, SERV, ARCHIVADO: 0 compra por exhibición
        target_days = int(params("inventory_target_days", category=cat))
        top_alert_cov_days = int(params("cat_top_alert_coverage_days", category=cat, default=30) or 30)
        st_status_map = exh_state["store_status_by_product"].get(pid, {})
        exhibition_stock_qty = 0
        exhibition_lines_detail: List[Dict[str, Any]] = []
        exhibition_transfer_suggestions: List[Dict[str, Any]] = []
        maestra_no_space_stores: List[str] = []

        if ccat in ("TOP", "EXMAE"):
            if sell_from_store:
                exhibition_stock_qty = sum(1 for s in st_status_map.values() if s["allowed"])
            else:
                free_for_floor = max(0.0, available_today + incoming_inv)
                for sid, sdata in st_status_map.items():
                    if sdata["state"] == "En piso" or sdata["state"] == "En camino":
                        continue
                    if sdata["obligation"] != "obligatoria":
                        continue
                    if not sdata["has_space_or_exit"]:
                        maestra_no_space_stores.append(sdata["store_name"])
                        continue
                    if free_for_floor >= 1.0:
                        free_for_floor -= 1.0
                        exhibition_transfer_suggestions.append({
                            "store_id": sid,
                            "store_name": sdata["store_name"],
                            "qty": 1,
                            "reason": "Trasladar pieza existente a piso en lugar de comprar",
                        })
                        continue
                    exhibition_stock_qty += 1
                    exhibition_lines_detail.append({
                        "store_id": sid,
                        "store_name": sdata["store_name"],
                        "qty": 1,
                        "exit_product": sdata.get("exit_candidate"),
                        "requires_commercial_confirmation": True,
                    })

        # Nivel objetivo y sugerido bruto
        use_simplified = (
            cat in simplified_cats
            and p.get("simplified_min_qty") is not None
            and p.get("simplified_max_qty") is not None
        )
        if use_simplified:
            s_min = float(p["simplified_min_qty"])
            s_max = float(p["simplified_max_qty"])
            target_level = s_max
            raw_need = max(0.0, s_max - total_to_sell) if total_to_sell < s_min else 0.0
        else:
            target_level = internal_daily_adj * (lead_time_days + target_days) + exhibition_stock_qty
            raw_need = max(0.0, target_level - total_to_sell)

        qty = int(math.ceil(raw_need)) if raw_need > 0 else 0
        zero_reason = None
        adjustments_log: List[Dict[str, Any]] = []

        # === AJUSTE 1: Mover antes de comprar (Regla 17.5: >30d de venta propia en bodega de tienda) ===
        transfer_qty = 0
        transfer_sources: List[Dict[str, Any]] = []
        if qty > 0:
            per_store_sales = s_info.get("per_store_sales") or {}
            for sid, wh_avail in inv_b["by_store_warehouse_avail"].items():
                if wh_avail <= 0:
                    continue
                if not is_store_warehouse_reliable(params, (stores.get(sid) or {}).get("code")):
                    continue
                st_u6 = float((per_store_sales.get(sid) or {}).get("units_6m") or 0.0)
                st_daily = (st_u6 / 6.0) / days_per_month if days_per_month > 0 else 0.0
                st_30d_need = st_daily * surplus_days
                surplus = int(math.floor(wh_avail - st_30d_need))
                if surplus > 0 and qty > 0:
                    use_tr = min(surplus, qty)
                    transfer_qty += use_tr
                    qty -= use_tr
                    transfer_sources.append({
                        "from_store_id": sid,
                        "from_store_name": stores[sid]["name"] if sid in stores else str(sid),
                        "qty": use_tr,
                    })
            if transfer_qty > 0:
                adjustments_log.append({
                    "step": 1,
                    "name": "Mover antes de comprar",
                    "detail": f"Se descuentan {transfer_qty} pzas de excedente en bodega de tienda (> {surplus_days}d).",
                })
                if qty == 0:
                    zero_reason = "mover_antes_de_comprar"

        # === AJUSTE 2: Redondeo a mínimo y múltiplo del proveedor ===
        min_q = max(1, int(p.get("min_order_qty") or 1))
        mult = max(1, int(p.get("order_multiple") or 1))
        min_mult_adjusted = False
        if qty > 0:
            before_mm = qty
            qty = max(min_q, int(math.ceil(qty / mult) * mult))
            if qty != before_mm:
                min_mult_adjusted = True
                adjustments_log.append({
                    "step": 2,
                    "name": "Mínimo y múltiplo de proveedor",
                    "detail": f"Redondeado de {before_mm} a {qty} (mín. {min_q}, múltiplo {mult}).",
                })

        # === AJUSTE 4 (pre-set): Reglas de categoría DOC 4 Sec. 5.7 y estatus ===
        substituted_stock = 0
        if status == "Sustituto" and rep_id and rep_id in inv_breakdown:
            prev_rel_wh = sum(
                float(q)
                for sid_w, q in inv_breakdown[rep_id]["by_store_warehouse_avail"].items()
                if q > 0 and is_store_warehouse_reliable(params, (stores.get(sid_w) or {}).get("code"))
            )
            substituted_stock = int(round(inv_breakdown[rep_id]["cedis_available"] + prev_rel_wh))

        has_open_po_in_descon = bool(
            ccat == "DESCON" and (incoming_inv > 0 or len(po_b["open_orders"]) > 0)
        )
        is_top_prod = bool(ccat == "TOP" or s_info.get("is_top", False))
        top_low_coverage_alert = bool(
            is_top_prod
            and not missing_required
            and (available_today <= 0 or (coverage_days is not None and coverage_days < top_alert_cov_days))
        )

        if missing_required:
            qty = 0
            zero_reason = "datos_faltantes"
            adjustments_log.append({
                "step": 4,
                "name": "Datos faltantes",
                "detail": f"Sin sugerido hasta completar: {', '.join(missing_required)}.",
            })
        elif ccat == "NEW":
            qty = 0
            zero_reason = "estatus_no_pedir"
            adjustments_log.append({
                "step": 4,
                "name": "Categoría NEW",
                "detail": "Nuevo en evaluación: 0 resurtido durante periodo de prueba.",
            })
        elif ccat == "DESCON":
            qty = 0
            zero_reason = "sustituto_con_existencia_anterior" if (status == "Sustituto" and substituted_stock > 0) else "estatus_no_pedir"
            adjustments_log.append({
                "step": 4,
                "name": "Categoría DESCON",
                "detail": "Descontinuado: resurtido bloqueado (0 piezas).",
            })
        elif ccat in NO_REORDER_CATEGORIES or status in NO_REORDER_STATUSES:
            qty = 0
            zero_reason = "estatus_no_pedir"
            adjustments_log.append({
                "step": 4,
                "name": "Regla de categoría",
                "detail": f"Categoría {ccat} ({status}): fuera de resurtido (0 piezas).",
            })

        # === AJUSTE 5: Sobrestock (>120d cobertura física) ===
        if (
            coverage_days is not None
            and coverage_days > overstock_days
            and ccat not in NO_REORDER_CATEGORIES
            and status not in NO_REORDER_STATUSES
            and not missing_required
        ):
            if qty > 0:
                adjustments_log.append({
                    "step": 5,
                    "name": "Sobrestock",
                    "detail": f"Cobertura {coverage_months:.1f} meses (> {overstock_days / days_per_month:.1f} meses): no se pide.",
                })
            qty = 0
            zero_reason = "sobrestock"

        # Promoción vigente a la fecha de llegada (próxima llegada o pedido nuevo)
        eta_for_promo = parse_date(po_b["next_arrival_date"]) or arrival_dt
        promo_at_arrival = _promotion_cycle_label(eta_for_promo, params)

        repl_by_prod[pid] = {
            "product_id": pid,
            "creata_category": ccat,
            "has_open_po_in_descon": has_open_po_in_descon,
            "top_low_coverage_alert": top_low_coverage_alert,
            "top_alert_coverage_days": top_alert_cov_days,
            "sell_from_store": sell_from_store,
            "origin": costs["origin"],
            "supplier_cost": costs["supplier_cost"],
            "merchandise_cost": costs["merchandise_cost"],
            "freight_cost": costs["freight_cost"],
            "freight_pct": costs["freight_pct"],
            "landed_unit_cost": costs["landed_cost"],
            "list_price": costs["list_price"],
            "markup": costs["markup"],
            "cbm_unit": round(cbm_unit, 3),
            "production_days": prod_days,
            "freight_days": freight_days,
            "lead_time_days": lead_time_days,
            "lead_time_source": lead_time_source,
            "target_inventory_days": target_days,
            "seasonality_index": round(seasonality_idx, 2),
            "demand_source": demand_source,
            "monthly_sales_adjusted": round(monthly_adjusted, 2),
            "_internal_daily_adjusted": internal_daily_adj,
            "cedis_available": int(round(inv_b["cedis_available"])),
            "cedis_physical": int(round(inv_b["cedis_physical"])),
            "store_physical_total": int(round(inv_b["store_total_physical"])),
            "store_floor_total": int(round(inv_b["store_floor_total"])),
            "store_warehouse_total": int(round(inv_b["store_warehouse_total"])),
            "reserved_total": int(round(inv_b["reserved_total"])),
            "rezagados_qty": int(round(inv_b["rezagados"])),
            "reparaciones_qty": int(round(inv_b["reparaciones"])),
            "outlet_qty": int(round(inv_b["outlet"])),
            "incompletos_qty": int(round(inv_b["incompletos"])),
            "total_physical_sellable": round(inv_b["cedis_physical"] + inv_b["store_total_physical"], 2),
            "inventory_by_location": inv_b["by_location"],
            "available_today": round(available_today, 2),
            "incoming_for_inventory": round(incoming_inv, 2),
            "incoming_for_customer": round(po_b["incoming_for_customer"], 2),
            "overdue_90_qty": round(po_b["overdue_90_qty"], 2),
            "has_overdue_po": po_b["has_overdue_po"],
            "has_overdue_po_90d": po_b["has_overdue_po_90d"],
            "open_orders": po_b["open_orders"],
            "next_arrival_date": po_b["next_arrival_date"],
            "next_arrival_days": po_b["next_arrival_days"],
            "promo_cycle_at_arrival": promo_at_arrival,
            "total_to_sell": round(total_to_sell, 2),
            "coverage_months": coverage_months,
            "is_healthy_rotation": is_healthy_rotation,
            "will_stockout_before_arrival": will_stockout_before_arrival,
            "exhibition_pieces_added": exhibition_stock_qty,
            "exhibition_lines": exhibition_lines_detail,
            "exhibition_transfers": exhibition_transfer_suggestions,
            "maestra_no_space_stores": maestra_no_space_stores,
            "use_simplified_min_max": use_simplified,
            "target_level": round(target_level, 2),
            "raw_need": round(raw_need, 2),
            "transfer_suggested_qty": transfer_qty,
            "transfer_sources": transfer_sources,
            "min_mult_adjusted": min_mult_adjusted,
            "set_adjusted": False,
            "complete_sets_available": None,
            "is_set_incomplete": False,
            "set_incomplete_detail": None,
            "substituted_stock": substituted_stock,
            "qty_before_budget": qty,
            "suggested_order_qty": qty,
            "out_of_budget": False,
            "budget_trimmed": False,
            "zero_reason": zero_reason,
            "missing_required_fields": missing_required,
            "uncertified_fields": uncertified_fields,
            "has_uncertified_data": len(uncertified_fields) > 0,
            "adjustments_log": adjustments_log,
            "commercial_adjustment_note": comm_adj_note,
        }

    # === AJUSTE 3: Sets amarrados en proporción y modulares completos (Reglas 17.2 y 17.3) ===
    for set_num, members in sets_map.items():
        if len(members) < 2:
            continue
        # Calcular sets completos disponibles = min(floor(avail_i / qty_per_set_i))
        avail_ratios = []
        floor_ratios = []
        for m in members:
            mpid = m["product_id"]
            qps = m["qty_per_set"]
            av = repl_by_prod[mpid]["available_today"]
            fl = repl_by_prod[mpid]["store_floor_total"]
            avail_ratios.append(av / qps)
            floor_ratios.append(fl / qps)
        complete_sets = int(math.floor(min(avail_ratios))) if avail_ratios else 0
        max_sets = max(avail_ratios) if avail_ratios else 0.0
        is_incomplete = (max_sets - complete_sets) >= 1.0 or (max(floor_ratios) - min(floor_ratios) >= 1.0)

        # Determinar juegos totales deseados a pedir según el miembro ancla (excluyendo categorías bloqueadas DOC 4)
        eligible_set_members = [
            m
            for m in members
            if products_by_id[m["product_id"]]["status"] not in NO_REORDER_STATUSES
            and repl_by_prod[m["product_id"]]["creata_category"] not in NO_REORDER_CATEGORIES
        ]
        needed_sets = max(
            ((repl_by_prod[m["product_id"]]["qty_before_budget"] / m["qty_per_set"]) for m in eligible_set_members),
            default=0.0,
        )
        needed_sets_int = int(math.ceil(needed_sets)) if needed_sets > 0 else 0

        for m in members:
            mpid = m["product_id"]
            r = repl_by_prod[mpid]
            m_status = products_by_id[mpid]["status"]
            m_ccat = r["creata_category"]
            r["complete_sets_available"] = complete_sets
            if is_incomplete:
                r["is_set_incomplete"] = True
                r["set_incomplete_detail"] = (
                    f"Set {set_num}: {complete_sets} set(s) completo(s) disponibles; piezas desbalanceadas."
                )
            if (
                needed_sets_int > 0
                and m_status not in NO_REORDER_STATUSES
                and m_ccat not in NO_REORDER_CATEGORIES
                and not r["missing_required_fields"]
                and r["zero_reason"] not in ("sobrestock", "mover_antes_de_comprar", "sustituto_con_existencia_anterior")
            ):
                transfer_cov = int(r.get("transfer_suggested_qty") or 0)
                req_for_set = max(0, needed_sets_int * m["qty_per_set"] - transfer_cov)
                if r["qty_before_budget"] < req_for_set:
                    old_q = r["qty_before_budget"]
                    min_q = max(1, int(products_by_id[mpid].get("min_order_qty") or 1))
                    mult = max(1, int(products_by_id[mpid].get("order_multiple") or 1))
                    new_q = max(min_q, int(math.ceil(req_for_set / mult) * mult))
                    r["qty_before_budget"] = new_q
                    r["suggested_order_qty"] = new_q
                    r["set_adjusted"] = True
                    r["zero_reason"] = None
                    r["adjustments_log"].append({
                        "step": 3,
                        "name": "Sets y modulares completos",
                        "detail": f"Ajustado de {old_q} a {new_q} pzas para mantener proporción de set {set_num} ({m['qty_per_set']} pza/set).",
                    })

    # === AJUSTE 6: Tope de presupuesto duro (Regla 17.1 + excepción Top) ===
    apply_budget_cap(
        budget_result["categories"],
        repl_by_prod,
        products_by_id,
        sales_by_prod,
        params,
    )

    # Registrar paso 6 en log y calcular costo/CBM final por producto
    for pid, r in repl_by_prod.items():
        p = products_by_id[pid]
        if r.get("zero_reason") == "sin_presupuesto":
            r["adjustments_log"].append({
                "step": 6,
                "name": "Tope de presupuesto",
                "detail": f"Sin presupuesto disponible en {p['category']}; sugerido pasa de {r['qty_before_budget']} a 0.",
            })
        elif r.get("out_of_budget"):
            r["adjustments_log"].append({
                "step": 6,
                "name": "Excepción Top fuera de presupuesto",
                "detail": "Top en riesgo de quiebre sugerido fuera de presupuesto; requiere autorización de dirección.",
            })
        elif r.get("budget_trimmed"):
            r["adjustments_log"].append({
                "step": 6,
                "name": "Tope de presupuesto",
                "detail": f"Ajustado de {r['qty_before_budget']} a {r['suggested_order_qty']} pzas para caber en presupuesto.",
            })

        eff_qty = (
            int(round(float(p["manual_order_qty"])))
            if p.get("manual_order_qty") is not None
            else int(r["suggested_order_qty"])
        )
        r["effective_order_qty"] = eff_qty
        r["order_cost_supplier"] = round(eff_qty * r["merchandise_cost"], 2)
        r["order_cost_freight"] = round(eff_qty * r["freight_cost"], 2)
        r["order_cost_landed"] = round(eff_qty * r["landed_unit_cost"], 2)
        r["order_cbm"] = round(eff_qty * r["cbm_unit"], 3)

    # === AJUSTE 7: Consolidación por proveedor (pesos, CBM y aviso contenedor importado) ===
    default_cont_cbm = float(params("container_full_cbm"))
    cont_min_fill_pct = float(params("container_min_fill_pct"))
    supplier_consolidation: Dict[int, Dict[str, Any]] = {}

    for pid, r in repl_by_prod.items():
        if r["effective_order_qty"] <= 0:
            continue
        p = products_by_id[pid]
        sid = p["supplier_id"]
        sup = suppliers.get(sid, {"name": "Proveedor", "origin": "nacional", "container_cbm_capacity": default_cont_cbm})
        entry = supplier_consolidation.setdefault(
            sid,
            {
                "supplier_id": sid,
                "supplier_name": sup["name"],
                "origin": sup.get("origin") or "nacional",
                "currency": sup.get("currency") or "Sin definir",
                "conditions_status": sup.get("conditions_status") or "OK",
                "lines_count": 0,
                "total_units": 0,
                "merchandise_cost": 0.0,
                "freight_cost": 0.0,
                "landed_cost": 0.0,
                "total_cbm": 0.0,
                "container_capacity_cbm": float(sup.get("container_cbm_capacity") or default_cont_cbm),
                "container_fill_pct": 0.0,
                "container_warning": None,
                "staggered_delivery_suggested": False,
            },
        )
        entry["lines_count"] += 1
        entry["total_units"] += r["effective_order_qty"]
        entry["merchandise_cost"] = round(entry["merchandise_cost"] + r["order_cost_supplier"], 2)
        entry["freight_cost"] = round(entry["freight_cost"] + r["order_cost_freight"], 2)
        entry["landed_cost"] = round(entry["landed_cost"] + r["order_cost_landed"], 2)
        entry["total_cbm"] = round(entry["total_cbm"] + r["order_cbm"], 3)

    for sid, entry in supplier_consolidation.items():
        cap = entry["container_capacity_cbm"] or default_cont_cbm
        fill_pct = round((entry["total_cbm"] / cap) * 100.0, 1) if cap > 0 else 0.0
        entry["container_fill_pct"] = fill_pct
        if entry["origin"] == "importado":
            if fill_pct < cont_min_fill_pct:
                entry["container_warning"] = (
                    f"Pedido importado al {fill_pct:.1f}% de contenedor ({entry['total_cbm']:.1f} de {cap:.0f} m³); "
                    f"consolidar o esperar llenado mínimo de {cont_min_fill_pct:.0f}%."
                )
            elif fill_pct > 100.0:
                entry["staggered_delivery_suggested"] = True
                entry["container_warning"] = (
                    f"Supera 1 contenedor ({entry['total_cbm']:.1f} m³); considerar entregas escalonadas."
                )

    # 5. Armar diccionario detallado `how_calculated` ("Cómo se calculó") por producto (si se solicita)
    if include_how_calculated:
        for pid, r in repl_by_prod.items():
            p = products_by_id[pid]
            sup = suppliers.get(p["supplier_id"], {"name": ""})
            s_info = sales_by_prod.get(pid, {})
            cons = supplier_consolidation.get(p["supplier_id"])
            r["how_calculated"] = {
                "sku": p["sku"],
                "product_name": p["name"],
                "category": p["category"],
                "sell_from_store_rule": (
                    "Sí (existencia en piso y bodega de tiendas suma a Disponible hoy)"
                    if r["sell_from_store"]
                    else (
                        "No (se entrega desde CEDIS; bodegas de tienda confiables suman y piso es exhibición)"
                        if any(is_store_warehouse_reliable(params, st.get("code")) for st in stores.values())
                        else "No (bodega de tienda confiable en No: solo CEDIS menos apartado cuenta en Disponible hoy; nada en tienda suma)"
                    )
                ),
                "demand": {
                    "sales_6m_monthly": s_info.get("sales_6m", []),
                    "avg_monthly_clean": s_info.get("avg_monthly_sales", 0.0),
                    "weighted_monthly_model_share": s_info.get("weighted_monthly_demand", 0.0),
                    "model_share_pct": round(float(s_info.get("model_demand_share", 1.0)) * 100.0, 1),
                    "demand_source": r["demand_source"],
                    "seasonality_index": r["seasonality_index"],
                    "commercial_adjustment": r["commercial_adjustment_note"],
                    "monthly_sales_adjusted": r["monthly_sales_adjusted"],
                },
                "lead_time": {
                    "source": r["lead_time_source"],
                    "production_days": r["production_days"],
                    "freight_days": r["freight_days"],
                    "total_days": r["lead_time_days"],
                    "target_inventory_days": r["target_inventory_days"],
                    "coverage_horizon_months": round((r["lead_time_days"] + r["target_inventory_days"]) / days_per_month, 1),
                },
                "inventory_position": {
                    "cedis_available": r["cedis_available"],
                    "store_warehouse_available": int(round(inv_breakdown[pid]["store_warehouse_avail_total"])),
                    "store_floor_physical": r["store_floor_total"],
                    "reserved_total": r["reserved_total"],
                    "available_today": r["available_today"],
                    "incoming_for_inventory": r["incoming_for_inventory"],
                    "incoming_for_customer_excluded": r["incoming_for_customer"],
                    "overdue_90_excluded_d2": r["overdue_90_qty"],
                    "total_to_sell": r["total_to_sell"],
                    "coverage_months": r["coverage_months"],
                },
                "target_and_adjustments": {
                    "exhibition_pieces_added": r["exhibition_pieces_added"],
                    "target_level": r["target_level"],
                    "raw_need": r["raw_need"],
                    "qty_before_budget": r["qty_before_budget"],
                    "suggested_order_qty": r["suggested_order_qty"],
                    "out_of_budget": r["out_of_budget"],
                    "adjustments": r["adjustments_log"],
                },
                "costs_without_iva": {
                    "supplier_name": sup.get("name", ""),
                    "origin": r["origin"],
                    "supplier_cost": r["supplier_cost"],
                    "merchandise_cost": r["merchandise_cost"],
                    "freight_pct": r["freight_pct"],
                    "freight_cost": r["freight_cost"],
                    "landed_unit_cost": r["landed_unit_cost"],
                    "order_cost_landed": r["order_cost_landed"],
                    "order_cbm": r["order_cbm"],
                    "supplier_container_warning": cons["container_warning"] if cons else None,
                },
                "uncertified_fields": r["uncertified_fields"],
            }
    else:
        for r in repl_by_prod.values():
            r["how_calculated"] = {}

    return {
        "as_of": as_of.isoformat(),
        "by_product": repl_by_prod,
        "supplier_consolidation": list(supplier_consolidation.values()),
        "overdue_orders": all_overdue_orders,
        "upcoming_arrivals_15d": upcoming_arrivals_15d,
    }
