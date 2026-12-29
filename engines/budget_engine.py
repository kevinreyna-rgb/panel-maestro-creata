"""Motor de Presupuesto por categoría, Prioridad dura, Simulador y Calendario de pagos (PM Sec. 9.4, 16, 17.1).

Implementa:
- Cálculo pasos A–G por categoría en costo puesto sin IVA, sin doble conteo de C:
  A = CEDIS + Rezagados (disponible)
  B = Bodega de tiendas (disponible; Piso NO cuenta)
  C = Por llegar para inventario (respetando D2: excluye vencidas > 90d si activo)
  D = Venta estimada (costo) de meses de espera (año anterior * crecimiento * estacionalidad)
  E = A + B + C - D
  F = Pronóstico costo de venta de los 2 meses presupuestados (con crecimiento y Casa Creata 70%)
  G = Inventario objetivo al cierre (60 días de costo de venta)
  Disponible = F + G - E; Tope bruto = F + G - (A + B - D); Comprometido = C.
- Prioridad dura Regla 17.1 (`Top en quiebre` > `Maestra rotación sana` > `Prueba` > `resto`,
  desempate menor cobertura -> mayor margen 12m) y excepción Top `"fuera de presupuesto"`.
- Reserva 8% para novedades en 2 ventanas post-feria (50%/50%; 0% fuera de ventanas).
- Lista de liberación (productos con dinero detenido ordenados por costo inmovilizado y días sin venta).
- Simulador en memoria (`conservador` / `base` / `optimista`).
- Calendario de pagos semanal (anticipo / entrega / crédito + pago separado de gastos de traída;
  desglose 55% en importados cuyo costo ya incluye traída).
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

from db import rows_to_dicts
from engines import (
    ParamResolver,
    compute_product_costs,
    get_as_of_date,
    is_store_warehouse_reliable,
    parse_date,
    shift_year_month,
    ym_str,
)


def _is_in_fair_window(as_of: date, params: ParamResolver, category: Optional[str] = None) -> Tuple[bool, str]:
    """Verifica si `as_of` está dentro de alguna de las 2 ventanas post-feria."""
    windows_dates = params("new_product_fair_windows_dates", category=category) or [
        ["02-15", "03-31"],
        ["08-15", "09-30"],
    ]
    mmdd = as_of.strftime("%m-%d")
    for idx, win in enumerate(windows_dates, start=1):
        if len(win) == 2 and win[0] <= mmdd <= win[1]:
            return True, f"Ventana {idx} ({win[0]} al {win[1]})"
    return False, "Fuera de ventana post-feria"


def _estimate_month_cogs(
    category: str,
    target_ym: str,
    sales_result: Dict[str, Any],
    stores_by_code: Dict[str, Dict[str, Any]],
    params: ParamResolver,
    growth_pct: float,
) -> float:
    """Estima el costo de venta de una categoría para un mes futuro `YYYY-MM`."""
    target_y, target_m = map(int, target_ym.split("-"))
    ly_ym = ym_str(target_y - 1, target_m)
    cat_cogs_map = sales_result.get("category_month_cogs", {}).get(category, {})
    cat_store_cogs = sales_result.get("category_store_month_cogs", {}).get(category, {})
    seasonality = sales_result.get("category_seasonality", {}).get(category) or sales_result.get("global_seasonality", {})
    growth_factor = 1.0 + (growth_pct / 100.0)

    base_cogs = float(cat_cogs_map.get(ly_ym, 0.0))

    # Regla tienda nueva Casa Creata sin historia (<3 meses reales): 70% de Puerto Cancún
    cc_store = stores_by_code.get("CC")
    pc_store = stores_by_code.get("PC")
    if cc_store and pc_store:
        cc_id = cc_store["id"]
        pc_id = pc_store["id"]
        cc_months_with_sales = sum(1 for v in cat_store_cogs.get(cc_id, {}).values() if v > 0)
        if cc_months_with_sales < 3:
            cc_ly = float(cat_store_cogs.get(cc_id, {}).get(ly_ym, 0.0))
            pc_ly = float(cat_store_cogs.get(pc_id, {}).get(ly_ym, 0.0))
            cc_pct = float(params("casa_creata_no_history_pct", category=category)) / 100.0
            expected_cc = pc_ly * cc_pct
            if expected_cc > cc_ly:
                base_cogs += (expected_cc - cc_ly)

    if base_cogs > 0:
        return base_cogs * growth_factor

    # Respaldo si esa categoría no tuvo datos exactamente hace 12 meses: promedio mensual * estacionalidad
    non_zero = [v for v in cat_cogs_map.values() if v > 0]
    if non_zero:
        avg_m = sum(non_zero) / len(non_zero)
        s_idx = float(seasonality.get(target_m, 1.0))
        return avg_m * s_idx * growth_factor
    return 0.0


def compute_category_budgets(
    conn: sqlite3.Connection,
    params: ParamResolver,
    sales_result: Dict[str, Any],
    *,
    as_of: Optional[date] = None,
    target_days_override: Optional[int] = None,
    growth_pct_override: Optional[float] = None,
    scenario: str = "base",
    category_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
    shared_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Calcula el presupuesto pasos A–G por categoría en costo puesto sin IVA."""
    as_of = as_of or get_as_of_date(conn)
    days_per_month = float(params("days_per_month"))
    category_overrides = category_overrides or {}
    sd = shared_data or {}

    stores = sd.get("stores") if "stores" in sd else rows_to_dicts(conn.execute("SELECT * FROM stores WHERE active = 1").fetchall())
    stores_by_code = {s["code"]: s for s in stores}
    store_wh_reliable: Dict[int, bool] = {
        int(s["id"]): is_store_warehouse_reliable(params, s.get("code")) for s in stores
    }
    locations = sd.get("locations") if "locations" in sd else rows_to_dicts(conn.execute("SELECT * FROM locations WHERE active = 1").fetchall())
    loc_type_by_id = {l["id"]: l["location_type"] for l in locations}
    loc_store_by_id = {l["id"]: l.get("store_id") for l in locations}
    suppliers = sd.get("suppliers") if "suppliers" in sd else {s["id"]: s for s in rows_to_dicts(conn.execute("SELECT * FROM suppliers").fetchall())}
    products = sd.get("products") if "products" in sd else rows_to_dicts(conn.execute("SELECT * FROM products WHERE archived = 0").fetchall())
    products_by_id = sd.get("products_by_id") if "products_by_id" in sd else {p["id"]: p for p in products}
    inv_rows = sd.get("inv_rows") if "inv_rows" in sd else rows_to_dicts(conn.execute("SELECT * FROM inventory_balances").fetchall())

    # Escenario del simulador (conservador / base / optimista)
    scenario_delta = 0.0
    if scenario == "conservador":
        scenario_delta = float(params("simulator_conservative_delta_pp"))
    elif scenario == "optimista":
        scenario_delta = float(params("simulator_optimistic_delta_pp"))

    # Costos puestos por producto
    landed_by_prod: Dict[int, float] = {}
    for p in products:
        sup = suppliers.get(p["supplier_id"], {"origin": "nacional", "name": ""})
        landed_by_prod[p["id"]] = compute_product_costs(p, sup, params)["landed_cost"]

    # Paso A (CEDIS + Rezagados disponible) y Paso B (Bodega tiendas confiable disponible; Piso y bodega no confiable = exhibición, NO cuentan)
    step_a_by_cat: Dict[str, float] = defaultdict(float)
    step_b_by_cat: Dict[str, float] = defaultdict(float)
    for inv in inv_rows:
        pid = inv["product_id"]
        if pid not in products_by_id:
            continue
        cat = products_by_id[pid]["category"]
        avail = max(0.0, float(inv["qty_physical"] or 0.0) - float(inv["qty_reserved"] or 0.0))
        if avail <= 0:
            continue
        ltype = loc_type_by_id.get(inv["location_id"])
        val_cost = avail * landed_by_prod[pid]
        if ltype in ("cedis", "rezagados"):
            step_a_by_cat[cat] += val_cost
        elif ltype == "store_warehouse":
            sid_loc = loc_store_by_id.get(inv["location_id"])
            if sid_loc is not None and store_wh_reliable.get(int(sid_loc), False):
                step_b_by_cat[cat] += val_cost

    # Paso C (Por llegar para inventario, respetando D2)
    exclude_90_enabled = bool(params("exclude_po_overdue_enabled"))
    exclude_90_days = int(params("exclude_po_overdue_days"))
    po_lines = (
        sd["open_po_lines"]
        if "open_po_lines" in sd
        else rows_to_dicts(
            conn.execute(
                """
                SELECT pol.*, po.current_promised_date, po.is_for_customer_order AS po_cust, po.status AS po_status
                FROM purchase_order_lines pol
                JOIN purchase_orders po ON po.id = pol.po_id
                WHERE po.status IN ('draft', 'open', 'partial') AND pol.line_status IN ('open', 'partial')
                """
            ).fetchall()
        )
    )
    step_c_by_cat: Dict[str, float] = defaultdict(float)
    for pol in po_lines:
        if pol["po_cust"] or pol["is_for_customer_order"]:
            continue
        pid = pol["product_id"]
        if pid not in products_by_id:
            continue
        rem = max(0.0, float(pol["qty_ordered"] or 0.0) - float(pol["qty_received"] or 0.0))
        if rem <= 0:
            continue
        prom_dt = parse_date(pol["current_promised_date"])
        days_over = (as_of - prom_dt).days if prom_dt else 0
        if exclude_90_enabled and days_over > exclude_90_days:
            continue
        cat = products_by_id[pid]["category"]
        step_c_by_cat[cat] += rem * landed_by_prod[pid]

    categories = sorted({p["category"] for p in products})
    budgets_by_cat: Dict[str, Dict[str, Any]] = {}

    for cat in categories:
        cat_ov = category_overrides.get(cat, {})
        target_days = int(
            cat_ov.get("target_days")
            if cat_ov.get("target_days") is not None
            else (target_days_override if target_days_override is not None else params("inventory_target_days", category=cat))
        )
        base_growth = float(
            cat_ov.get("growth_pct")
            if cat_ov.get("growth_pct") is not None
            else (growth_pct_override if growth_pct_override is not None else params("expected_growth_pct", category=cat))
        )
        eff_growth = base_growth + scenario_delta

        offsets = params("budget_period_offset_months", category=cat) or [3, 4]
        # PM p. 29: meses 3 y 4 después del mes del pedido (pedido dic = mes 1 -> feb = +2, mar = +3)
        bud_month_deltas = sorted({max(0, int(o) - 1) for o in offsets}) or [2, 3]
        first_bud_delta = bud_month_deltas[0]
        wait_month_deltas = list(range(1, first_bud_delta))

        wait_yms = [ym_str(*shift_year_month(as_of.year, as_of.month, d)) for d in wait_month_deltas]
        bud_yms = [ym_str(*shift_year_month(as_of.year, as_of.month, d)) for d in bud_month_deltas]

        step_a = round(step_a_by_cat.get(cat, 0.0), 2)
        step_b = round(step_b_by_cat.get(cat, 0.0), 2)
        step_c = round(step_c_by_cat.get(cat, 0.0), 2)

        step_d = round(
            sum(_estimate_month_cogs(cat, ym, sales_result, stores_by_code, params, eff_growth) for ym in wait_yms),
            2,
        )
        step_e = round(step_a + step_b + step_c - step_d, 2)

        step_f = round(
            sum(_estimate_month_cogs(cat, ym, sales_result, stores_by_code, params, eff_growth) for ym in bud_yms),
            2,
        )
        bud_days = max(1.0, len(bud_yms) * days_per_month)
        step_g = round((step_f / bud_days) * target_days, 2)

        # Disponible = F + G - E (sin doble conteo de C)
        available = round(step_f + step_g - step_e, 2)
        # Tope bruto total (antes de restar C) = F + G - (A + B - D) = available + C
        gross_cap = round(available + step_c, 2)

        # Reserva de 8% para novedades en 2 ventanas post-feria (PM Sec. 9.4)
        in_window, window_label = _is_in_fair_window(as_of, params, category=cat)
        reserve_pct = float(params("new_products_reserve_pct", category=cat))
        annual_cogs_est = sum(
            float(v) for v in (sales_result.get("category_month_cogs", {}).get(cat, {}) or {}).values()
        )
        if annual_cogs_est > 0:
            # Normalizar si hay 24 meses de historia
            n_months = max(1, len(sales_result.get("category_month_cogs", {}).get(cat, {})))
            annual_cogs_est = (annual_cogs_est / n_months) * 12.0 * (1.0 + eff_growth / 100.0)
        else:
            annual_cogs_est = (step_f / max(1, len(bud_yms))) * 12.0

        novelty_reserve = round((annual_cogs_est * (reserve_pct / 100.0)) * 0.5, 2) if in_window else 0.0
        if available > 0:
            novelty_reserve = min(novelty_reserve, round(available * 0.5, 2))
        else:
            novelty_reserve = 0.0
        available_for_replenishment = round(available - novelty_reserve, 2)

        budgets_by_cat[cat] = {
            "category": cat,
            "scenario": scenario,
            "target_days": target_days,
            "growth_pct": round(eff_growth, 1),
            "wait_months": wait_yms,
            "budgeted_months": bud_yms,
            "steps": {
                "A": step_a,
                "B": step_b,
                "C": step_c,
                "D": step_d,
                "E": step_e,
                "F": step_f,
                "G": step_g,
                "available": available,
            },
            "steps_explained": [
                {"step": "A", "label": "Inventario en CEDIS y rezagados (disponible, costo puesto sin IVA)", "amount": step_a},
                {"step": "B", "label": "Inventario en bodega de tiendas (el piso no cuenta, costo puesto sin IVA)", "amount": step_b},
                {"step": "C", "label": "Por llegar para inventario (órdenes abiertas vigentes, costo puesto sin IVA)", "amount": step_c},
                {"step": "D", "label": f"Venta estimada de meses de espera ({', '.join(wait_yms)})", "amount": step_d},
                {"step": "E", "label": "Inventario disponible al inicio del periodo (A + B + C − D)", "amount": step_e},
                {"step": "F", "label": f"Pronóstico de costo de venta del periodo ({', '.join(bud_yms)})", "amount": step_f},
                {"step": "G", "label": f"Inventario objetivo al cierre ({target_days} días de costo de venta)", "amount": step_g},
                {"step": "Disponible", "label": "Disponible para comprar (F + G − E)", "amount": available},
            ],
            "gross_cap": gross_cap,
            "committed": step_c,
            "available": available,
            "novelty_reserve": novelty_reserve,
            "novelty_window_active": in_window,
            "novelty_window_label": window_label,
            "available_for_replenishment": available_for_replenishment,
            "current_order_cost": 0.0,
            "out_of_budget_top_cost": 0.0,
            "out_of_budget_top_count": 0,
            "used_cost": step_c,
            "used_pct": round((step_c / gross_cap * 100.0), 1) if gross_cap > 0 else (100.0 if step_c > 0 or available < 0 else 0.0),
            "remaining_after_order": available,
        }

    return {
        "as_of": as_of.isoformat(),
        "scenario": scenario,
        "categories": budgets_by_cat,
    }


def apply_budget_cap(
    budgets_by_cat: Dict[str, Dict[str, Any]],
    replenishment_by_prod: Dict[int, Dict[str, Any]],
    products_by_id: Dict[int, Dict[str, Any]],
    sales_by_prod: Dict[int, Dict[str, Any]],
    params: ParamResolver,
) -> None:
    """Aplica el tope duro de presupuesto por categoría con prioridad Regla 17.1 y excepción Top.

    Modifica `replenishment_by_prod` y actualiza `current_order_cost` / `used_pct` en `budgets_by_cat`.
    """
    # Pre-agrupar todos los productos por categoría (O(N) en vez de O(N * C))
    all_pids_by_cat: Dict[str, List[int]] = defaultdict(list)
    lines_by_cat: Dict[str, List[int]] = defaultdict(list)
    for pid, p in products_by_id.items():
        cat = p["category"]
        all_pids_by_cat[cat].append(pid)
        rinfo = replenishment_by_prod.get(pid)
        if rinfo and rinfo.get("qty_before_budget", 0) > 0:
            lines_by_cat[cat].append(pid)

    for cat, bcat in budgets_by_cat.items():
        pids = lines_by_cat.get(cat, [])
        avail_pool = max(0.0, float(bcat["available_for_replenishment"]))
        remaining_pool = avail_pool

        def _priority_key(pid: int) -> Tuple[int, float, float]:
            p = products_by_id[pid]
            s = sales_by_prod.get(pid, {})
            r = replenishment_by_prod[pid]
            is_top = bool(s.get("is_top", False))
            will_stockout = bool(r.get("will_stockout_before_arrival", False))
            healthy_rot = bool(r.get("is_healthy_rotation", False))

            # Regla 17.1: 0=Top en riesgo quiebre, 1=Maestra rotación sana, 2=Prueba, 3=resto
            if is_top and will_stockout:
                level = 0
            elif p["status"] == "Maestra" and healthy_rot:
                level = 1
            elif p["status"] == "Prueba":
                level = 2
            else:
                level = 3

            cov = r.get("coverage_months")
            cov_sort = float(cov) if cov is not None else 9999.0
            margin_12m = float(s.get("margin_generated_12m", 0.0))
            return (level, cov_sort, -margin_12m)

        pids.sort(key=_priority_key)

        order_cost_total = 0.0
        oob_top_cost = 0.0
        oob_top_count = 0

        for pid in pids:
            r = replenishment_by_prod[pid]
            p = products_by_id[pid]
            s = sales_by_prod.get(pid, {})
            need_qty = int(r["qty_before_budget"])
            unit_landed = float(r["landed_unit_cost"])
            line_cost = need_qty * unit_landed
            is_top = bool(s.get("is_top", False))
            will_stockout = bool(r.get("will_stockout_before_arrival", False))
            min_q = max(1, int(p.get("min_order_qty") or 1))
            mult = max(1, int(p.get("order_multiple") or 1))

            if unit_landed <= 0 or line_cost <= remaining_pool:
                r["suggested_order_qty"] = need_qty
                r["out_of_budget"] = False
                remaining_pool = max(0.0, remaining_pool - line_cost)
                order_cost_total += line_cost
            else:
                # Intentar ajuste parcial si cabe al menos min_order_qty
                affordable = int(remaining_pool // unit_landed) if unit_landed > 0 else 0
                if affordable >= min_q:
                    adj = (affordable // mult) * mult
                    if adj >= min_q:
                        adj_cost = adj * unit_landed
                        r["suggested_order_qty"] = adj
                        r["out_of_budget"] = False
                        r["budget_trimmed"] = True
                        remaining_pool = max(0.0, remaining_pool - adj_cost)
                        order_cost_total += adj_cost
                        continue

                # Excepción Top en riesgo de quiebre -> sugerir "fuera de presupuesto"
                if is_top and will_stockout:
                    r["suggested_order_qty"] = need_qty
                    r["out_of_budget"] = True
                    r["out_of_budget_cost"] = round(line_cost, 2)
                    oob_top_cost += line_cost
                    oob_top_count += 1
                    order_cost_total += line_cost
                else:
                    r["suggested_order_qty"] = 0
                    r["out_of_budget"] = False
                    r["zero_reason"] = "sin_presupuesto"

        # También considerar cantidades manuales editadas por Compras para el presupuesto en curso (O(N))
        manual_order_cost = 0.0
        for pid in all_pids_by_cat.get(cat, ()):
            p = products_by_id[pid]
            r = replenishment_by_prod.get(pid)
            if not r:
                continue
            eff_qty = (
                int(round(float(p["manual_order_qty"])))
                if p.get("manual_order_qty") is not None
                else int(r.get("suggested_order_qty") or 0)
            )
            manual_order_cost += eff_qty * float(r["landed_unit_cost"])

        committed = float(bcat["committed"])
        gross_cap = float(bcat["gross_cap"])
        avail_val = float(bcat["available"])
        used_cost = round(committed + manual_order_cost, 2)
        used_pct = round((used_cost / gross_cap * 100.0), 1) if gross_cap > 0 else (100.0 if used_cost > 0 or avail_val < 0 else 0.0)
        rem_after = round(avail_val - manual_order_cost, 2)
        cat_amber_pct = float(params("semaphore_budget_amber_pct", category=cat))

        if avail_val < 0 or rem_after < 0 or used_pct > 100.0:
            sem_color = "rojo"
            sem_label = "Excedido"
            sem_action = "Ver lista de liberación"
        elif used_pct >= cat_amber_pct:
            sem_color = "ámbar"
            sem_label = f"{used_pct:.0f}% usado"
            sem_action = None
        else:
            sem_color = "verde"
            sem_label = f"{used_pct:.0f}% usado"
            sem_action = None

        bcat["suggested_order_cost"] = round(order_cost_total, 2)
        bcat["current_order_cost"] = round(manual_order_cost, 2)
        bcat["out_of_budget_top_cost"] = round(oob_top_cost, 2)
        bcat["out_of_budget_top_count"] = oob_top_count
        bcat["used_cost"] = used_cost
        bcat["used_pct"] = used_pct
        bcat["remaining_after_order"] = rem_after
        bcat["semaphore"] = {
            "color": sem_color,
            "label": sem_label,
            "icon": "error" if sem_color == "rojo" else ("warning" if sem_color == "ámbar" else "check_circle"),
            "action": sem_action,
        }


def build_release_list(
    products_by_id: Dict[int, Dict[str, Any]],
    sales_by_prod: Dict[int, Dict[str, Any]],
    repl_by_prod: Dict[int, Dict[str, Any]],
    disc_by_prod: Dict[int, Dict[str, Any]],
    exh_state: Dict[str, Any],
    params: ParamResolver,
) -> List[Dict[str, Any]]:
    """Construye la Lista de liberación: productos con dinero detenido ordenados por costo inmovilizado."""
    overstock_days = int(params("overstock_days"))
    days_per_month = float(params("days_per_month"))
    items: List[Dict[str, Any]] = []

    for pid, p in products_by_id.items():
        r = repl_by_prod.get(pid, {})
        s = sales_by_prod.get(pid, {})
        d = disc_by_prod.get(pid, {})
        avail = float(r.get("available_today") or 0.0)
        if avail <= 0:
            continue
        cov_m = r.get("coverage_months")
        cov_d = (cov_m * days_per_month) if cov_m is not None else 9999.0
        u12 = float(s.get("units_12m_clean") or 0.0)
        dns = exh_state["max_days_no_sale_by_product"].get(pid, 0)

        if cov_d > overstock_days or u12 <= 0 or p["status"] in ("Rezagado", "Outlet"):
            immobilized_cost = round(avail * float(r.get("landed_unit_cost") or 0.0), 2)
            items.append({
                "product_id": pid,
                "sku": p["sku"],
                "name": p["name"],
                "category": p["category"],
                "status": p["status"],
                "available_today": int(round(avail)),
                "immobilized_cost": immobilized_cost,
                "coverage_months": cov_m,
                "days_on_floor_no_sale": dns,
                "units_12m_clean": round(u12, 1),
                "current_discount_pct": float(p.get("current_discount_pct") or 20.0),
                "suggested_discount_pct": float(d.get("suggested_discount_pct") or p.get("current_discount_pct") or 20.0),
                "why_discount": d.get("why_discount", ""),
            })

    items.sort(key=lambda x: (-x["immobilized_cost"], -x["days_on_floor_no_sale"]))
    return items


def compute_payment_calendar(
    conn: sqlite3.Connection,
    params: ParamResolver,
    repl_by_prod: Dict[int, Dict[str, Any]],
    products_by_id: Dict[int, Dict[str, Any]],
    as_of: Optional[date] = None,
    *,
    shared_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Genera el calendario de pagos semanal (comprometido + pedido en curso + gastos de traída aparte)."""
    as_of = as_of or get_as_of_date(conn)
    sd = shared_data or {}
    suppliers = sd.get("suppliers") if "suppliers" in sd else {s["id"]: s for s in rows_to_dicts(conn.execute("SELECT * FROM suppliers").fetchall())}
    exclude_90_enabled = bool(params("exclude_po_overdue_enabled"))
    exclude_90_days = int(params("exclude_po_overdue_days"))
    overdue_eta_days = int(params("overdue_po_estimated_eta_days"))
    imp_comp_raw = params("imported_freight_components_pct") or {
        "flete_maritimo": 45.0,
        "arancel": 25.0,
        "agente_aduanal": 15.0,
        "logistica_nacional": 15.0,
    }
    imp_comp_total = sum(float(v) for v in imp_comp_raw.values()) or 100.0
    imp_comp_ratios = {k: float(v) / imp_comp_total for k, v in imp_comp_raw.items()}

    weeks: Dict[str, Dict[str, Any]] = {}
    totals_fb = {
        "nacional_flete": 0.0,
        "importado_total": 0.0,
        "importado_desglose": {
            "flete_maritimo": 0.0,
            "arancel": 0.0,
            "agente_aduanal": 0.0,
            "logistica_nacional": 0.0,
        },
        "total_gastos_traida": 0.0,
    }

    def _add_payment(
        pay_date: date,
        kind: str,
        amount: float,
        detail: Dict[str, Any],
        *,
        freight_origin: Optional[str] = None,
    ) -> None:
        if amount <= 0.01:
            return
        iso_y, iso_w, _ = pay_date.isocalendar()
        wkey = f"{iso_y}-W{iso_w:02d}"
        monday = pay_date - timedelta(days=pay_date.weekday())
        entry = weeks.setdefault(
            wkey,
            {
                "week": wkey,
                "week_start": monday.isoformat(),
                "committed_merchandise": 0.0,
                "committed_freight": 0.0,
                "proposed_merchandise": 0.0,
                "proposed_freight": 0.0,
                "committed_total": 0.0,
                "proposed_total": 0.0,
                "total": 0.0,
                "freight_breakdown": {
                    "nacional_flete": 0.0,
                    "importado_total": 0.0,
                    "importado_desglose": {
                        "flete_maritimo": 0.0,
                        "arancel": 0.0,
                        "agente_aduanal": 0.0,
                        "logistica_nacional": 0.0,
                    },
                    "total_gastos_traida": 0.0,
                },
                "items": [],
            },
        )
        entry[kind] = round(entry[kind] + amount, 2)
        entry["committed_total"] = round(entry["committed_merchandise"] + entry["committed_freight"], 2)
        entry["proposed_total"] = round(entry["proposed_merchandise"] + entry["proposed_freight"], 2)
        entry["total"] = round(entry["committed_total"] + entry["proposed_total"], 2)

        if freight_origin is not None:
            wfb = entry["freight_breakdown"]
            if freight_origin == "importado":
                wfb["importado_total"] = round(wfb["importado_total"] + amount, 2)
                totals_fb["importado_total"] = round(totals_fb["importado_total"] + amount, 2)
                for comp_key, ratio in imp_comp_ratios.items():
                    part = round(amount * ratio, 2)
                    wfb["importado_desglose"][comp_key] = round(
                        wfb["importado_desglose"].get(comp_key, 0.0) + part, 2
                    )
                    totals_fb["importado_desglose"][comp_key] = round(
                        totals_fb["importado_desglose"].get(comp_key, 0.0) + part, 2
                    )
            else:
                wfb["nacional_flete"] = round(wfb["nacional_flete"] + amount, 2)
                totals_fb["nacional_flete"] = round(totals_fb["nacional_flete"] + amount, 2)
            wfb["total_gastos_traida"] = round(wfb["nacional_flete"] + wfb["importado_total"], 2)
            totals_fb["total_gastos_traida"] = round(
                totals_fb["nacional_flete"] + totals_fb["importado_total"], 2
            )

        entry["items"].append({**detail, "pay_date": pay_date.isoformat(), "amount": round(amount, 2), "bucket": kind})

    pending_terms_suppliers: Dict[str, float] = defaultdict(float)

    def _schedule_line(
        sup: Dict[str, Any],
        merch_total: float,
        freight_total: float,
        order_dt: date,
        arrival_dt: date,
        prod_days: int,
        is_proposed: bool,
        label: str,
        category: str,
    ) -> None:
        adv_raw = sup.get("payment_advance_pct")
        deliv_raw = sup.get("payment_delivery_pct")
        cred_raw = sup.get("payment_credit_pct")
        cond_status = sup.get("conditions_status") or "OK"
        origin = sup.get("origin") or "nacional"

        merch_bucket = "proposed_merchandise" if is_proposed else "committed_merchandise"
        freight_bucket = "proposed_freight" if is_proposed else "committed_freight"

        # Si el proveedor tiene condición comercial Pendiente (NULL), no inventar fechas de pago de mercancía
        if cond_status == "Pendiente" or (adv_raw is None and deliv_raw is None and cred_raw is None):
            if merch_total > 0:
                pending_terms_suppliers[sup.get("name") or "Proveedor"] += merch_total
        else:
            adv_pct = float(adv_raw or 0.0) / 100.0
            deliv_pct = float(deliv_raw or 0.0) / 100.0
            cred_pct = float(cred_raw or 0.0) / 100.0
            cred_days = int(sup.get("credit_days") or 0)
            trigger = sup.get("payment_trigger_event") or "recepcion"
            event_lbl = (sup.get("credit_event_label") or "").strip().lower()

            # 1. Anticipo
            if adv_pct > 0:
                adv_dt = order_dt if order_dt >= as_of else as_of
                if is_proposed or order_dt >= as_of:
                    _add_payment(
                        adv_dt,
                        merch_bucket,
                        merch_total * adv_pct,
                        {"supplier": sup["name"], "category": category, "concept": f"Anticipo {int(round(adv_pct * 100))}% — {label}"},
                    )

            # 2. Liquidación contra entrega / embarque / producción terminada
            if deliv_pct > 0:
                if trigger == "produccion_terminada" or "producción terminada" in event_lbl:
                    base_dt = order_dt + timedelta(days=prod_days)
                    deliv_dt = max(as_of, base_dt + timedelta(days=cred_days if cred_days > 0 else 60))
                elif trigger == "embarque" or "fletera" in event_lbl:
                    deliv_dt = max(as_of, order_dt + timedelta(days=prod_days))
                elif trigger == "recepcion" or "cedis" in event_lbl or "recepción" in event_lbl:
                    deliv_dt = max(as_of, arrival_dt)
                elif origin == "importado":
                    base_dt = order_dt + timedelta(days=prod_days)
                    deliv_dt = max(as_of, base_dt + timedelta(days=60 if cred_days == 0 else cred_days))
                else:
                    deliv_dt = max(as_of, arrival_dt)
                _add_payment(
                    deliv_dt,
                    merch_bucket,
                    merch_total * deliv_pct,
                    {"supplier": sup["name"], "category": category, "concept": f"Liquidación {int(round(deliv_pct * 100))}% — {label}"},
                )

            # 3. Crédito (soporta los 5 eventos de Paso 2: factura, fletera, CEDIS, producción terminada, día 28 del mes)
            if cred_pct > 0:
                if trigger == "dia_28_mes" or "día 28" in event_lbl or "dia 28" in event_lbl:
                    op_ref = arrival_dt if arrival_dt >= order_dt else order_dt
                    base_c = date(op_ref.year, op_ref.month, 28)
                elif trigger in ("orden", "factura") or "factura" in event_lbl:
                    base_c = order_dt
                elif trigger in ("embarque", "produccion_terminada") or "fletera" in event_lbl or "producción" in event_lbl:
                    base_c = order_dt + timedelta(days=prod_days)
                else:
                    base_c = arrival_dt
                cred_dt = max(as_of, base_c + timedelta(days=cred_days))
                _add_payment(
                    cred_dt,
                    merch_bucket,
                    merch_total * cred_pct,
                    {"supplier": sup["name"], "category": category, "concept": f"Crédito {cred_days}d ({int(round(cred_pct * 100))}%) — {label}"},
                )

        # 4. Gastos de traída (flete / importación) siempre como pago aparte en la fecha estimada de llegada
        if freight_total > 0:
            _add_payment(
                max(as_of, arrival_dt),
                freight_bucket,
                freight_total,
                {
                    "supplier": sup["name"],
                    "category": category,
                    "origin": origin,
                    "concept": (
                        f"Gastos de traída (55% importación: flete marítimo, arancel, agente aduanal, logística nacional) — {label}"
                        if origin == "importado"
                        else f"Gastos de traída (flete nacional) — {label}"
                    ),
                },
                freight_origin=origin,
            )

    # A. Órdenes abiertas comprometidas
    open_pos = (
        sd["open_po_lines"]
        if "open_po_lines" in sd
        else rows_to_dicts(
            conn.execute(
                """
                SELECT pol.*, po.po_number, po.supplier_id, po.order_date, po.current_promised_date,
                       po.is_for_customer_order AS po_cust
                FROM purchase_order_lines pol
                JOIN purchase_orders po ON po.id = pol.po_id
                WHERE po.status IN ('draft', 'open', 'partial') AND pol.line_status IN ('open', 'partial')
                """
            ).fetchall()
        )
    )
    for pol in open_pos:
        if pol["po_cust"] or pol["is_for_customer_order"]:
            continue
        pid = pol["product_id"]
        if pid not in products_by_id:
            continue
        rem = max(0.0, float(pol["qty_ordered"] or 0.0) - float(pol["qty_received"] or 0.0))
        if rem <= 0:
            continue
        prom_dt = parse_date(pol["current_promised_date"]) or (as_of + timedelta(days=30))
        days_over = (as_of - prom_dt).days
        if exclude_90_enabled and days_over > exclude_90_days:
            continue
        eta = (as_of + timedelta(days=overdue_eta_days)) if days_over > 0 else prom_dt
        ord_dt = parse_date(pol["order_date"]) or as_of
        p = products_by_id[pid]
        sup = suppliers.get(pol["supplier_id"], {"name": "Proveedor", "origin": "nacional"})
        costs = compute_product_costs(p, sup, params)
        prod_d = int(
            p.get("production_days")
            or sup.get("production_days_backup")
            or params("default_production_days", category=p["category"])
        )
        _schedule_line(
            sup,
            rem * costs["merchandise_cost"],
            rem * costs["freight_cost"],
            ord_dt,
            eta,
            prod_d,
            False,
            pol["po_number"],
            p["category"],
        )

    # B. Pedido en curso (cantidades editadas o sugeridas)
    for pid, p in products_by_id.items():
        r = repl_by_prod.get(pid)
        if not r:
            continue
        qty = (
            int(round(float(p["manual_order_qty"])))
            if p.get("manual_order_qty") is not None
            else int(r.get("suggested_order_qty") or 0)
        )
        if qty <= 0:
            continue
        sup = suppliers.get(p["supplier_id"], {"name": "Proveedor", "origin": "nacional"})
        costs = compute_product_costs(p, sup, params)
        lt_days = int(r.get("lead_time_days") or 45)
        prod_d = int(
            p.get("production_days")
            or sup.get("production_days_backup")
            or params("default_production_days", category=p["category"])
        )
        _schedule_line(
            sup,
            qty * costs["merchandise_cost"],
            qty * costs["freight_cost"],
            as_of,
            as_of + timedelta(days=lt_days),
            prod_d,
            True,
            f"Pedido {p['sku']}",
            p["category"],
        )

    ordered_weeks = sorted(weeks.values(), key=lambda x: x["week_start"])
    return {
        "as_of": as_of.isoformat(),
        "weeks": ordered_weeks,
        "total_committed": round(sum(w["committed_total"] for w in ordered_weeks), 2),
        "total_proposed": round(sum(w["proposed_total"] for w in ordered_weeks), 2),
        "total_freight": round(sum(w["committed_freight"] + w["proposed_freight"] for w in ordered_weeks), 2),
        "freight_breakdown": totals_fb,
        "pending_payment_terms_suppliers": [
            {"supplier_name": sname, "amount_mxn": round(amt, 2)}
            for sname, amt in sorted(pending_terms_suppliers.items(), key=lambda x: -x[1])
        ],
        "grand_total": round(sum(w["total"] for w in ordered_weeks), 2),
    }


def simulate_budget(
    conn: sqlite3.Connection,
    params: ParamResolver,
    sales_result: Dict[str, Any],
    *,
    scenario: str = "base",
    target_days: Optional[int] = None,
    growth_pct: Optional[float] = None,
    category_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Simulador en memoria para pantalla Presupuesto (no guarda nada sin 'Aplicar')."""
    return compute_category_budgets(
        conn,
        params,
        sales_result,
        target_days_override=target_days,
        growth_pct_override=growth_pct,
        scenario=scenario,
        category_overrides=category_overrides,
    )
