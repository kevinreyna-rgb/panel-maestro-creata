"""Motor de Descuentos, Reloj de rezagados, Dinámicos, Sensibilidad e Impacto (PM Sec. 9.5, 15, 16, 17.6–17.7).

Implementa:
- Escalera parametrizada (20 / 25-30-35 / 40-45-50 / 55-60).
- Piso de 35% margen sobre costo de proveedor y tope 35% descuento en Exhibición Maestra (Regla 17.6).
- Sin piso de margen en Rezagado, Outlet y Baja (prioridad recuperar capital).
- Reloj de rezagados (Regla 17.7): 40% días 0-13, 45% días 14-27, 50% día 28+, sugerencia Outlet 55%/60%.
- Sensibilidad al precio desde `daily_snapshots` + ventas (>= 2 cambios por paso de 5pp: Alta/Media/Baja/Sin datos).
- Sugerido siguiente promoción (considerando cobertura proyectada a llegada de mercancía).
- Ajustes dinámicos semanales (<70% esperado y >120d -> subir; >130% y <tiempo entrega -> bajar)
  y Política de inventario (entrar/salir de descuento de sobrestock).
- Vista de impacto del lote (`compute_batch_impact`) y Resultado de la promoción anterior.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

from db import now_iso, rows_to_dicts
from engines import (
    NO_DISCOUNT_CATEGORIES,
    ParamResolver,
    compute_margin_pct,
    get_as_of_date,
    is_multiple_of_5,
    parse_date,
    round_discount_to_multiple_of_5,
)
from engines.category_engine import compute_descon_cycle_step, resolve_product_category


class DiscountOverrideRequired(ValueError):
    """Indica que el descuento no es múltiplo de 5 y exige contraseña + motivo (Sec. 6)."""


def _step_ladder(current: float, delta_steps: int, ladder: List[float]) -> float:
    if not ladder:
        return current
    sorted_l = sorted(float(x) for x in ladder)
    if delta_steps > 0 and current < sorted_l[0]:
        return sorted_l[min(len(sorted_l) - 1, delta_steps - 1)]
    if delta_steps < 0 and current > sorted_l[-1]:
        return sorted_l[max(0, len(sorted_l) + delta_steps)]
    # Encontrar escalón más cercano
    idx = min(range(len(sorted_l)), key=lambda i: abs(sorted_l[i] - current))
    new_idx = max(0, min(len(sorted_l) - 1, idx + delta_steps))
    return sorted_l[new_idx]


def _enforce_maestra_bounds(
    proposed_disc: float,
    list_price: float,
    supplier_cost: float,
    ladder: List[float],
    max_disc: float,
    min_margin: float,
) -> Tuple[float, bool]:
    """Aplica tope 35% descuento y piso 35% margen sobre costo proveedor en Maestra/EXMAE/TOP (Regla 17.6)."""
    capped = min(proposed_disc, max_disc)
    hit_limit = capped < proposed_disc
    sorted_l = sorted(float(x) for x in ladder)
    if list_price > 0 and supplier_cost > 0:
        while compute_margin_pct(list_price, capped, supplier_cost) < min_margin:
            lower = [x for x in sorted_l if x < capped]
            if not lower:
                hit_limit = True
                break
            capped = lower[-1]
            hit_limit = True
    return capped, hit_limit


def validate_discount_assignment(
    prod: Dict[str, Any],
    new_disc: float,
    params: ParamResolver,
    *,
    enforce_ladder: bool = True,
    override_authorized: bool = False,
    margin_floor_waived: bool = False,
) -> Dict[str, Any]:
    """Valida una asignación manual o de lote de descuento contra múltiplos de 5 (Sec. 6), TOP y Regla 17.6 de Maestra/EXMAE."""
    if new_disc < 0.0 or new_disc > 100.0:
        raise ValueError("El descuento debe estar entre 0% y 100%.")

    cat = prod.get("category")
    ccat = resolve_product_category(prod)
    mult = int(params("inv_analysis_discount_multiple", default=5) or 5)
    max_disc_cap = float(params("inv_analysis_max_discount_pct", default=60.0) or 60.0)
    is_std_multiple = (
        abs(new_disc) < 1e-6
        or (10.0 <= new_disc <= max_disc_cap and is_multiple_of_5(new_disc, step=mult))
    )
    if enforce_ladder and not is_std_multiple and not override_authorized:
        raise DiscountOverrideRequired(
            f"{prod.get('sku', 'Producto')}: el descuento ({new_disc:g}%) debe ser 0% o múltiplo de {mult} entre 10% y {int(max_disc_cap)}%. Otro valor requiere contraseña y motivo."
        )

    list_price = float(prod.get("list_price") or 0.0)
    supplier_cost = float(prod.get("cost") or 0.0)
    status = prod.get("status") or ""
    next_net_price = round(list_price * (1.0 - new_disc / 100.0), 2)
    margin_after = round(compute_margin_pct(list_price, new_disc, supplier_cost), 1)

    maestra_max = float(params("maestra_max_discount_pct", category=cat))
    maestra_min_m = float(params("maestra_min_margin_pct", category=cat))
    agg_min = float(params("aggressive_discount_min_pct", category=cat))
    is_exmae_or_maestra = (status == "Maestra") or (ccat == "EXMAE")

    if ccat == "TOP" and not margin_floor_waived:
        if new_disc >= agg_min:
            raise ValueError(
                f"{prod.get('sku', 'Producto')} es categoría TOP: queda fuera de descuento agresivo (≥{agg_min:.0f}%)."
            )
        if supplier_cost > 1.0 and list_price > 0.0 and margin_after < maestra_min_m:
            raise ValueError(
                f"{prod.get('sku', 'Producto')} quedaría con margen {margin_after:.1f}%, debajo del piso de {maestra_min_m:.0f}% en TOP."
            )
    elif is_exmae_or_maestra and not margin_floor_waived:
        if new_disc > maestra_max:
            raise ValueError(
                f"{prod.get('sku', 'Producto')} está en Exhibición Maestra: el descuento ({new_disc:g}%) supera el tope de {maestra_max:.0f}%."
            )
        if supplier_cost > 1.0 and list_price > 0.0 and margin_after < maestra_min_m:
            raise ValueError(
                f"{prod.get('sku', 'Producto')} quedaría con margen {margin_after:.1f}%, debajo del piso de {maestra_min_m:.0f}% en Maestra."
            )

    return {
        "next_net_price": next_net_price,
        "margin_after_pct": margin_after,
        "maestra_discount_violation": (is_exmae_or_maestra and new_disc > maestra_max) or (ccat == "TOP" and new_disc >= agg_min),
        "maestra_margin_violation": (is_exmae_or_maestra or ccat == "TOP") and supplier_cost > 1.0 and list_price > 0.0 and margin_after < maestra_min_m,
        "off_multiple_5": not is_std_multiple,
    }


def migrate_discounts_to_multiples_of_5(
    conn: sqlite3.Connection,
    *,
    actor: str = "sistema",
    user: Optional[Dict[str, Any]] = None,
    max_cap: float = 60.0,
) -> Dict[str, Any]:
    """Migra de forma idempotente descuentos vigentes que no sean múltiplos de 5 (Sec. 6)."""
    rows = rows_to_dicts(
        conn.execute(
            """
            SELECT id, sku, name, current_discount_pct, manual_discount_pct
            FROM products
            WHERE archived = 0
            ORDER BY id
            """
        ).fetchall()
    )
    now = now_iso()
    migrated: List[Dict[str, Any]] = []
    for r in rows:
        pid = int(r["id"])
        curr = float(r["current_discount_pct"] or 0.0)
        new_curr = round_discount_to_multiple_of_5(curr, step=5, max_cap=max_cap) if curr > 0 else 0.0
        curr_changed = abs(new_curr - curr) > 1e-6

        man_raw = r.get("manual_discount_pct")
        man_changed = False
        new_man = man_raw
        if man_raw is not None:
            man_f = float(man_raw)
            new_man = round_discount_to_multiple_of_5(man_f, step=5, max_cap=max_cap) if man_f > 0 else 0.0
            man_changed = abs(new_man - man_f) > 1e-6

        if curr_changed or man_changed:
            conn.execute(
                "UPDATE products SET current_discount_pct = ?, manual_discount_pct = ? WHERE id = ?",
                (new_curr, new_man, pid),
            )
            if curr_changed:
                conn.execute(
                    """
                    INSERT INTO discount_migration_log (
                        product_id, sku, product_name, old_discount_pct, new_discount_pct,
                        migrated_by, migrated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (pid, r["sku"], r["name"] or "", curr, new_curr, actor, now),
                )
                migrated.append(
                    {
                        "product_id": pid,
                        "sku": r["sku"],
                        "product_name": r["name"] or "",
                        "old_discount_pct": curr,
                        "new_discount_pct": new_curr,
                    }
                )
            if user is not None:
                from security import record_audit

                record_audit(
                    conn,
                    user=user,
                    entity_type="discount_migration",
                    entity_id=pid,
                    product_id=pid,
                    field_name="current_discount_pct",
                    old_value=curr,
                    new_value=new_curr,
                    reason="Migración de descuentos a múltiplos de 5 (Complemento 15 dic Sec. 6)",
                )

    return {
        "migrated_count": len(migrated),
        "items": migrated,
        "migrated_at": now,
    }


def _compute_price_sensitivity_and_effect(
    conn: sqlite3.Connection,
    products_by_id: Dict[int, Dict[str, Any]],
    params: ParamResolver,
    as_of: date,
    *,
    shared_data: Optional[Dict[str, Any]] = None,
) -> Dict[int, Dict[str, Any]]:
    """Calcula sensibilidad al precio (>=2 cambios por 5pp) y efecto 60d antes/después."""
    days_per_month = float(params("days_per_month"))
    min_changes = int(params("sensitivity_min_changes"))
    step_pp = float(params("sensitivity_step_pp"))
    high_pct = float(params("sensitivity_high_pct"))
    med_pct = float(params("sensitivity_medium_pct"))
    effect_win = int(params("analysis_price_window_days"))
    sd = shared_data or {}

    if "snap_rows" in sd and "locations" in sd:
        loc_type_map = {l["id"]: l["location_type"] for l in sd["locations"]}
        snap_rows = [
            {
                "snapshot_date": r["snapshot_date"],
                "product_id": r["product_id"],
                "discount_pct": r["discount_pct"],
                "location_type": loc_type_map.get(r["location_id"], ""),
                "qty_physical": r["qty_physical"],
            }
            for r in sd["snap_rows"]
        ]
    else:
        snap_rows = rows_to_dicts(
            conn.execute(
                """
                SELECT ds.snapshot_date, ds.product_id, ds.discount_pct, l.location_type, ds.qty_physical
                FROM daily_snapshots ds
                JOIN locations l ON l.id = ds.location_id
                JOIN products p ON p.id = ds.product_id
                WHERE p.archived = 0
                ORDER BY ds.product_id, ds.snapshot_date
                """
            ).fetchall()
        )

    # Por producto y fecha: (discount_pct, on_floor_stores_count)
    day_disc_floor: Dict[int, Dict[str, Tuple[float, int]]] = defaultdict(dict)
    for r in snap_rows:
        pid = r["product_id"]
        if pid not in products_by_id:
            continue
        dt = r["snapshot_date"]
        disc = round(float(r["discount_pct"] or 0.0), 1)
        prev_d, prev_fc = day_disc_floor[pid].get(dt, (disc, 0))
        add_fc = 1 if (r["location_type"] == "store_floor" and float(r["qty_physical"] or 0.0) > 0) else 0
        day_disc_floor[pid][dt] = (max(prev_d, disc), prev_fc + add_fc)

    # Ventas limpias con descuento válido por producto y fecha/mes (Complemento Sec. 3: discount_valid=1 y sin Informativo)
    if "sales_rows" in sd:
        sales_rows = [
            r
            for r in sd["sales_rows"]
            if r["channel"] == "Tienda"
            and not r["is_return"]
            and (r.get("order_status") or "").strip().lower() != "informativo"
            and ((r.get("discount_valid") is None) or bool(r.get("discount_valid")))
        ]
    else:
        sales_rows = rows_to_dicts(
            conn.execute(
                """
                SELECT sh.sale_date, sh.product_id, sh.units, sh.discount_pct,
                       sh.discount_valid, sh.order_status
                FROM sales_history sh
                JOIN products p ON p.id = sh.product_id
                WHERE p.archived = 0 AND sh.channel = 'Tienda' AND sh.is_return = 0
                  AND COALESCE(sh.discount_valid, 1) = 1
                  AND LOWER(COALESCE(sh.order_status, '')) != 'informativo'
                ORDER BY sh.sale_date
                """
            ).fetchall()
        )

    distinct_snap_days = len({r["snapshot_date"] for r in snap_rows})
    has_3m_snapshots = distinct_snap_days >= 90
    base_disc_max = float(params("base_discount_max_pct"))
    agg_disc_min = float(params("aggressive_discount_min_pct"))

    sales_by_prod_date: Dict[int, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
    # Por producto y mes: unidades vendidas y descuento ponderado (para estimación histórica de sensibilidad)
    sales_by_prod_ym_units: Dict[int, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
    sales_by_prod_ym_dwsum: Dict[int, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for sr in sales_rows:
        pid = sr["product_id"]
        if pid not in products_by_id:
            continue
        u = float(sr["units"] or 0.0)
        if u <= 0:
            continue
        sdate = sr["sale_date"]
        ym = sdate[:7]
        d_val = float(sr["discount_pct"] or 0.0)
        sales_by_prod_date[pid][sdate] += u
        sales_by_prod_ym_units[pid][ym] += u
        sales_by_prod_ym_dwsum[pid][ym] += d_val * u

    def _estimate_from_monthly_history(pid: int) -> Optional[Dict[str, Any]]:
        """Primera estimación de sensibilidad al precio comparando venta mensual en periodos
        con distinto descuento válido (<=25% vs >=35% o distintos escalones >=5pp; Complemento pág. 4)."""
        ym_u = sales_by_prod_ym_units.get(pid)
        if not ym_u or len(ym_u) < 2:
            return None
        ym_dw = sales_by_prod_ym_dwsum[pid]
        base_months_u: List[float] = []
        base_months_d: List[float] = []
        agg_months_u: List[float] = []
        agg_months_d: List[float] = []
        all_pts: List[Tuple[float, float]] = []
        for ym, u in ym_u.items():
            avg_d = ym_dw[ym] / u if u > 0 else 0.0
            all_pts.append((avg_d, u))
            if avg_d <= base_disc_max:
                base_months_u.append(u)
                base_months_d.append(avg_d)
            elif avg_d >= agg_disc_min:
                agg_months_u.append(u)
                agg_months_d.append(avg_d)

        if base_months_u and agg_months_u:
            low_u = sum(base_months_u) / len(base_months_u)
            high_u = sum(agg_months_u) / len(agg_months_u)
            low_d = sum(base_months_d) / len(base_months_d)
            high_d = sum(agg_months_d) / len(agg_months_d)
        else:
            # Comparar meses en cuartil inferior vs superior de descuento si difieren >= step_pp
            all_pts.sort(key=lambda x: x[0])
            if all_pts[-1][0] - all_pts[0][0] < step_pp:
                return None
            mid = len(all_pts) // 2
            low_part = all_pts[:mid]
            high_part = all_pts[mid:]
            low_d = sum(x[0] for x in low_part) / len(low_part)
            high_d = sum(x[0] for x in high_part) / len(high_part)
            if high_d - low_d < step_pp:
                return None
            low_u = sum(x[1] for x in low_part) / len(low_part)
            high_u = sum(x[1] for x in high_part) / len(high_part)

        dd = high_d - low_d
        if dd < step_pp or low_u <= 0:
            return None
        pct_change = ((high_u - low_u) / low_u) * 100.0
        norm_5pp = (pct_change / dd) * step_pp
        if norm_5pp >= high_pct:
            lbl = "Alta"
        elif norm_5pp >= med_pct:
            lbl = "Media"
        else:
            lbl = "Baja"
        return {
            "price_sensitivity": lbl,
            "price_sensitivity_is_estimate": True,
            "price_sensitivity_source": "estimacion",
            "sensitivity_pct_per_5pp": round(norm_5pp, 1),
            "discount_changes_count": len({round(p[0] / 5.0) * 5.0 for p in all_pts}) - 1,
            "price_effect_pct": round(pct_change, 1),
            "price_change_before_monthly": round(low_u, 1),
            "price_change_after_monthly": round(high_u, 1),
            "last_price_change_label": f"estimación ({int(round(low_d))}% vs {int(round(high_d))}%)",
        }

    results: Dict[int, Dict[str, Any]] = {}
    for pid in products_by_id:
        timeline = sorted(day_disc_floor.get(pid, {}).items()) if has_3m_snapshots else []
        if not timeline:
            est = _estimate_from_monthly_history(pid)
            if est is not None:
                results[pid] = est
            else:
                results[pid] = {
                    "price_sensitivity": "Sin datos",
                    "price_sensitivity_is_estimate": False,
                    "price_sensitivity_source": "sin_datos",
                    "sensitivity_pct_per_5pp": None,
                    "discount_changes_count": 0,
                    "price_effect_pct": None,
                    "price_change_before_monthly": None,
                    "price_change_after_monthly": None,
                    "last_price_change_label": None,
                }
            continue

        # Detectar regímenes de descuento y conteo de cambios
        regimes: List[Dict[str, Any]] = []
        changes_dates: List[Tuple[str, float, float]] = []
        prev_disc = None
        for dt, (disc, fc) in timeline:
            if prev_disc is None or abs(disc - prev_disc) >= 0.5:
                if prev_disc is not None:
                    changes_dates.append((dt, prev_disc, disc))
                regimes.append({"discount": disc, "start": dt, "end": dt, "floor_days": 0, "units": 0.0, "days": 0})
                prev_disc = disc
            reg = regimes[-1]
            reg["end"] = dt
            reg["days"] += 1
            reg["floor_days"] += max(0, int(fc))
            reg["units"] += sales_by_prod_date[pid].get(dt, 0.0)

        # Agregar también niveles históricos de descuento en sales_history si snapshots solo cubren 95d
        changes_count = len(changes_dates)
        elasticities: List[float] = []
        for i in range(1, len(regimes)):
            r_prev = regimes[i - 1]
            r_cur = regimes[i]
            dd = r_cur["discount"] - r_prev["discount"]
            if abs(dd) < 1.0:
                continue
            if (r_prev["floor_days"] == 0) != (r_cur["floor_days"] == 0):
                continue
            denom_prev = r_prev["floor_days"] if r_prev["floor_days"] > 0 else max(1, r_prev["days"])
            denom_cur = r_cur["floor_days"] if r_cur["floor_days"] > 0 else max(1, r_cur["days"])
            rate_prev = (r_prev["units"] / denom_prev) * days_per_month
            rate_cur = (r_cur["units"] / denom_cur) * days_per_month
            if rate_prev > 0:
                pct_change = ((rate_cur - rate_prev) / rate_prev) * 100.0
                norm_per_step = (pct_change / dd) * step_pp
                elasticities.append(norm_per_step)
            elif rate_cur > 0 and dd > 0:
                elasticities.append(high_pct)

        if changes_count < min_changes or not elasticities:
            est = _estimate_from_monthly_history(pid) if not has_3m_snapshots else None
            if est is not None:
                results[pid] = est
            else:
                results[pid] = {
                    "price_sensitivity": "Sin datos",
                    "price_sensitivity_is_estimate": False,
                    "price_sensitivity_source": "sin_datos",
                    "sensitivity_pct_per_5pp": None,
                    "discount_changes_count": changes_count,
                    "price_effect_pct": None,
                    "price_change_before_monthly": None,
                    "price_change_after_monthly": None,
                    "last_price_change_label": None,
                }
            continue

        avg_el = sum(elasticities) / len(elasticities)
        if avg_el >= high_pct:
            sens_label = "Alta"
        elif avg_el >= med_pct:
            sens_label = "Media"
        else:
            sens_label = "Baja"

        # Efecto del último cambio de descuento (ventana 60d antes vs después)
        last_dt_str, old_d, new_d = changes_dates[-1]
        last_dt = parse_date(last_dt_str) or as_of
        before_start = (last_dt - timedelta(days=effect_win)).isoformat()
        after_end = (last_dt + timedelta(days=effect_win)).isoformat()
        u_before = sum(
            u for sd, u in sales_by_prod_date[pid].items() if before_start <= sd < last_dt_str
        )
        u_after = sum(
            u for sd, u in sales_by_prod_date[pid].items() if last_dt_str <= sd <= after_end
        )
        days_after = max(1, min(effect_win, (as_of - last_dt).days + 1))
        before_m = (u_before / effect_win) * days_per_month
        after_m = (u_after / days_after) * days_per_month
        eff_pct = (((after_m - before_m) / before_m) * 100.0) if before_m > 0 else (100.0 if after_m > 0 else 0.0)

        results[pid] = {
            "price_sensitivity": sens_label,
            "price_sensitivity_is_estimate": False,
            "price_sensitivity_source": "foto_diaria",
            "sensitivity_pct_per_5pp": round(avg_el, 1),
            "discount_changes_count": changes_count,
            "price_effect_pct": round(eff_pct, 1),
            "price_change_before_monthly": round(before_m, 1),
            "price_change_after_monthly": round(after_m, 1),
            "last_price_change_label": f"{last_dt_str[:7]} ({int(old_d)}%→{int(new_d)}%)",
        }

    return results


def compute_discount_engine(
    conn: sqlite3.Connection,
    params: ParamResolver,
    sales_result: Dict[str, Any],
    repl_result: Dict[str, Any],
    exh_state: Dict[str, Any],
    as_of: Optional[date] = None,
    *,
    shared_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Ejecuta el motor de descuentos (siguiente promoción, dinámicos, política inventario y reloj rezagados)."""
    as_of = as_of or get_as_of_date(conn)
    days_per_month = float(params("days_per_month"))
    sd = shared_data or {}

    products = sd.get("products") if "products" in sd else rows_to_dicts(conn.execute("SELECT * FROM products WHERE archived = 0").fetchall())
    products_by_id = sd.get("products_by_id") if "products_by_id" in sd else {p["id"]: p for p in products}

    ladder = [float(x) for x in (params("discount_ladder_steps") or [20, 25, 30, 35, 40, 45, 50, 55, 60])]
    sensitivity_by_prod = _compute_price_sensitivity_and_effect(conn, products_by_id, params, as_of, shared_data=sd)

    sales_by_prod = sales_result["by_product"]
    repl_by_prod = repl_result["by_product"]

    by_product: Dict[int, Dict[str, Any]] = {}
    dynamic_adjustments: List[Dict[str, Any]] = []
    rezagado_clock_items: List[Dict[str, Any]] = []

    for p in products:
        pid = p["id"]
        cat = p["category"]
        status = p["status"]
        s_info = sales_by_prod.get(pid, {})
        r_info = repl_by_prod.get(pid, {})
        ccat = r_info.get("creata_category") or s_info.get("creata_category") or resolve_product_category(p)
        sens_info = sensitivity_by_prod.get(pid, {})

        base_disc = float(params("base_discount_pct", category=cat))
        maestra_max_disc = float(params("maestra_max_discount_pct", category=cat))
        maestra_min_margin = float(params("maestra_min_margin_pct", category=cat))
        agg_disc_min = float(params("aggressive_discount_min_pct", category=cat))
        overstock_days = int(params("overstock_days", category=cat))
        rez_cand_days = int(params("rezagado_candidate_days", category=cat))
        baja_days = int(params("baja_suggestion_days", category=cat))

        descon_start_pct = float(params("descon_step_start_pct", category=cat, default=30.0) or 30.0)
        outlet_s1_pct = float(params("outlet_step1_pct", category=cat))
        outlet_s2_pct = float(params("outlet_step2_pct", category=cat))

        dyn_win_days = int(params("dynamic_window_days", category=cat))
        dyn_up_ratio = float(params("dynamic_up_sales_ratio_pct", category=cat))
        dyn_up_cov = int(params("dynamic_up_min_coverage_days", category=cat))
        dyn_down_ratio = float(params("dynamic_down_sales_ratio_pct", category=cat))

        curr_disc = float(p.get("current_discount_pct") if p.get("current_discount_pct") is not None else base_disc)
        list_price = float(r_info.get("list_price") or p.get("list_price") or 0.0)
        sup_cost = float(r_info.get("supplier_cost") or p.get("cost") or 0.0)
        landed_cost = float(r_info.get("landed_unit_cost") or sup_cost)
        avail_today = float(r_info.get("available_today") or 0.0)
        incoming_inv = float(r_info.get("incoming_for_inventory") or 0.0)
        total_phys = float(r_info.get("total_physical_sellable") or 0.0)
        monthly_adj = float(r_info.get("monthly_sales_adjusted") or 0.0)
        lead_days = int(r_info.get("lead_time_days") or 45)

        # Cobertura proyectada considerando llegadas en los próximos 30 días (ciclo promoción)
        arriving_in_cycle = 0.0
        for oo in r_info.get("open_orders", []):
            if oo.get("excluded_by_d2") or oo.get("is_for_customer_order"):
                continue
            eta_dt = parse_date(oo.get("estimated_eta"))
            if eta_dt and (eta_dt - as_of).days <= int(days_per_month):
                arriving_in_cycle += float(oo.get("qty_pending") or 0.0)

        projected_stock = avail_today + arriving_in_cycle
        if monthly_adj > 0:
            proj_cov_months = round(projected_stock / monthly_adj, 1)
            proj_cov_days = (projected_stock / monthly_adj) * days_per_month
        else:
            proj_cov_months = None
            proj_cov_days = 9999.0 if projected_stock > 0 else 0.0

        cov_months = r_info.get("coverage_months")
        cov_days = (cov_months * days_per_month) if cov_months is not None else (9999.0 if avail_today > 0 else 0.0)

        dns = exh_state["max_days_no_sale_by_product"].get(pid, 0)
        st_map = exh_state["store_status_by_product"].get(pid, {})
        on_floor_any = any(s["state"] == "En piso" for s in st_map.values())
        allowed_any = any(s["allowed"] for s in st_map.values())
        sensitivity = sens_info.get("price_sensitivity", "Sin datos")
        is_top = bool(ccat == "TOP" or s_info.get("is_top", False))
        top_non_agg_cap = max([base_disc] + [x for x in ladder if x < agg_disc_min])

        # --- 1. Ciclo DESCON 30->35->40->45->50% cada 14d + sugerencia outlet a +14d (DOC 4 Sec. 5.8) ---
        rezagado_days = 0
        next_clock_date = None
        next_clock_pct = None
        suggest_outlet = False
        clock_disc = curr_disc
        if ccat == "DESCON" and status != "Outlet":
            start_dt = (
                parse_date(p.get("rezagado_start_date"))
                or parse_date(p.get("category_last_changed_at"))
                or as_of
            )
            offset_d = int(p.get("rezagado_clock_offset_days") or 0)
            paused = bool(p.get("rezagado_clock_paused"))
            rezagado_days = max(0, (as_of - start_dt).days + offset_d)
            descon_info = compute_descon_cycle_step(
                rezagado_days,
                curr_disc,
                params,
                category=cat,
                paused=paused,
            )
            clock_disc = float(descon_info["discount_pct"])
            pieces_left = int(round(avail_today + r_info.get("rezagados_qty", 0) + r_info.get("store_floor_total", 0)))
            suggest_outlet = bool(descon_info["suggest_outlet"]) and pieces_left > 0
            raw_next_pct = descon_info.get("next_step_pct")
            raw_next_in = descon_info.get("next_step_in_days")
            if paused:
                next_clock_pct = raw_next_pct
                next_clock_date = None
            elif suggest_outlet:
                next_clock_pct = outlet_s1_pct
                next_clock_date = as_of.isoformat()
            else:
                next_clock_pct = raw_next_pct if raw_next_pct is not None else outlet_s1_pct
                next_clock_date = (
                    (as_of + timedelta(days=int(raw_next_in))).isoformat()
                    if raw_next_in is not None
                    else None
                )

            net_p = list_price * (1.0 - clock_disc / 100.0)
            rezagado_clock_items.append({
                "product_id": pid,
                "sku": p["sku"],
                "name": p["name"],
                "category": cat,
                "creata_category": ccat,
                "rezagado_start_date": start_dt.isoformat(),
                "days_in_clock": rezagado_days,
                "paused": paused,
                "current_discount_pct": curr_disc,
                "clock_discount_pct": clock_disc,
                "next_step_date": next_clock_date,
                "next_step_pct": next_clock_pct,
                "suggest_send_to_outlet": suggest_outlet,
                "pieces_remaining": pieces_left,
                "cost_to_recover": round(pieces_left * landed_cost, 2),
                "projected_recovery_mxn": round(pieces_left * net_p, 2),
            })

        # --- 2. Sugerido para la siguiente promoción (DOC 4 Sec. 5.7) ---
        suggested_disc = curr_disc
        reason_code = "mantener"
        maestra_cap_hit = False

        if ccat in NO_DISCOUNT_CATEGORIES:
            # NEW, SPEC, PROJECT, TALLER, SERV, ARCHIVADO: descuento bloqueado
            suggested_disc = curr_disc
            reason_code = "sin_descuento_configurado" if curr_disc <= 0.0 else "mantener"
        elif ccat == "DESCON":
            if status == "Outlet":
                suggested_disc = outlet_s2_pct if dns >= baja_days else max(curr_disc, outlet_s1_pct)
                reason_code = "outlet_baja"
            elif suggest_outlet:
                suggested_disc = max(curr_disc, outlet_s1_pct)
                reason_code = "sugerir_outlet"
            else:
                suggested_disc = max(curr_disc, clock_disc)
                reason_code = "reloj_rezagados"
        elif ccat == "TOP" or is_top:
            # TOP: fuera de descuento agresivo (< agg_disc_min) y piso de margen Maestra
            top_cap = min(maestra_max_disc, top_non_agg_cap)
            if total_phys <= 0 and incoming_inv <= 0:
                suggested_disc = base_disc
                reason_code = "sin_existencia"
            elif r_info.get("will_stockout_before_arrival") and curr_disc > base_disc:
                suggested_disc = max(base_disc, _step_ladder(curr_disc, -1, ladder))
                reason_code = "top_riesgo_quiebre"
            elif proj_cov_days > overstock_days and not (total_phys > 0 and allowed_any and not on_floor_any):
                if sensitivity == "Baja":
                    suggested_disc = min(curr_disc, top_cap)
                    reason_code = "sensibilidad_baja"
                else:
                    cand = _step_ladder(curr_disc, 1, ladder)
                    suggested_disc, maestra_cap_hit = _enforce_maestra_bounds(
                        cand, list_price, sup_cost, ladder, top_cap, maestra_min_margin
                    )
                    reason_code = "sobrestock_tope_maestra" if maestra_cap_hit else "sobrestock"
            elif p.get("pre_overstock_discount_pct") is not None and curr_disc > float(p["pre_overstock_discount_pct"]):
                suggested_disc = min(float(p["pre_overstock_discount_pct"]), top_cap)
                reason_code = "mantener"
            else:
                suggested_disc = min(curr_disc, top_cap)
                reason_code = "mantener"
            suggested_disc, hit_top = _enforce_maestra_bounds(
                suggested_disc, list_price, sup_cost, ladder, top_cap, maestra_min_margin
            )
            maestra_cap_hit = maestra_cap_hit or hit_top
        elif ccat == "EXMAE" or status == "Maestra":
            # EXMAE: solo por exceso de cobertura (no por días sin venta), máx 35% y margen mínimo 35%
            if total_phys <= 0 and incoming_inv <= 0:
                suggested_disc = base_disc
                reason_code = "sin_existencia"
            elif total_phys > 0 and allowed_any and not on_floor_any:
                suggested_disc = curr_disc
                reason_code = "no_exhibido"
            elif proj_cov_days > overstock_days:
                if sensitivity == "Baja":
                    suggested_disc = curr_disc
                    reason_code = "sensibilidad_baja"
                else:
                    cand = _step_ladder(curr_disc, 1, ladder)
                    suggested_disc, maestra_cap_hit = _enforce_maestra_bounds(
                        cand, list_price, sup_cost, ladder, maestra_max_disc, maestra_min_margin
                    )
                    reason_code = "sobrestock_tope_maestra" if maestra_cap_hit else "sobrestock"
            elif p.get("pre_overstock_discount_pct") is not None and curr_disc > float(p["pre_overstock_discount_pct"]):
                suggested_disc = float(p["pre_overstock_discount_pct"])
                reason_code = "mantener"
            else:
                suggested_disc = curr_disc
                reason_code = "mantener"
            suggested_disc, hit_exm = _enforce_maestra_bounds(
                suggested_disc, list_price, sup_cost, ladder, maestra_max_disc, maestra_min_margin
            )
            maestra_cap_hit = maestra_cap_hit or hit_exm
        else:
            # LINE: por cobertura y días sin venta
            if total_phys <= 0 and incoming_inv <= 0:
                suggested_disc = base_disc
                reason_code = "sin_existencia"
            elif total_phys > 0 and allowed_any and not on_floor_any:
                suggested_disc = curr_disc
                reason_code = "no_exhibido"
            elif dns >= baja_days:
                suggested_disc = _step_ladder(curr_disc, 1, ladder)
                reason_code = "sugerencia_baja"
            elif dns >= rez_cand_days:
                cand = _step_ladder(curr_disc, 1, ladder)
                suggested_disc = max(cand, descon_start_pct)
                reason_code = "candidato_rezagado"
            elif proj_cov_days > overstock_days:
                if sensitivity == "Baja":
                    suggested_disc = curr_disc
                    reason_code = "sensibilidad_baja"
                else:
                    suggested_disc = _step_ladder(curr_disc, 1, ladder)
                    reason_code = "sobrestock"
            elif p.get("pre_overstock_discount_pct") is not None and curr_disc > float(p["pre_overstock_discount_pct"]):
                suggested_disc = float(p["pre_overstock_discount_pct"])
                reason_code = "mantener"
            else:
                suggested_disc = curr_disc
                reason_code = "mantener"

        # --- 3. Ajustes dinámicos semanales & Política de inventario (PM Sec. 16 p. 29) ---
        expected_30d = float(r_info.get("_internal_daily_adjusted") or 0.0) * dyn_win_days
        actual_30d = float(s_info.get("units_30d_demand") or 0.0)
        sales_vs_expected_pct = round((actual_30d / expected_30d * 100.0), 1) if expected_30d > 0 else 100.0

        dynamic_suggested_disc: Optional[float] = None
        dynamic_reason_code: Optional[str] = None
        dynamic_trigger: Optional[str] = None

        if ccat in ("TOP", "EXMAE", "LINE") and total_phys > 0:
            if sales_vs_expected_pct < dyn_up_ratio and cov_days > dyn_up_cov and sensitivity != "Baja":
                cand_d = _step_ladder(curr_disc, 1, ladder)
                if ccat == "TOP" or is_top:
                    cand_d, _ = _enforce_maestra_bounds(
                        cand_d, list_price, sup_cost, ladder, min(maestra_max_disc, top_non_agg_cap), maestra_min_margin
                    )
                elif ccat == "EXMAE" or status == "Maestra":
                    cand_d, _ = _enforce_maestra_bounds(
                        cand_d, list_price, sup_cost, ladder, maestra_max_disc, maestra_min_margin
                    )
                if cand_d > curr_disc:
                    dynamic_suggested_disc = cand_d
                    dynamic_reason_code = "dinamico_subir"
                    dynamic_trigger = f"Venta 30d al {sales_vs_expected_pct:.0f}% de esperada y cobertura {cov_months or 0:.1f} meses"
            elif sales_vs_expected_pct > dyn_down_ratio and cov_days < lead_days and curr_disc > base_disc:
                cand_d = max(base_disc, _step_ladder(curr_disc, -1, ladder))
                if cand_d < curr_disc:
                    dynamic_suggested_disc = cand_d
                    dynamic_reason_code = "dinamico_bajar"
                    dynamic_trigger = f"Venta 30d al {sales_vs_expected_pct:.0f}% de esperada y cobertura menor al tiempo de entrega"
            elif p.get("pre_overstock_discount_pct") is not None and cov_days <= overstock_days:
                prev_d = float(p["pre_overstock_discount_pct"])
                if prev_d < curr_disc:
                    dynamic_suggested_disc = prev_d
                    dynamic_reason_code = "politica_inventario_regresar"
                    dynamic_trigger = "Regresó a cobertura normal (política de inventario)"

        if dynamic_suggested_disc is not None:
            dynamic_adjustments.append({
                "product_id": pid,
                "sku": p["sku"],
                "name": p["name"],
                "category": cat,
                "status": status,
                "creata_category": ccat,
                "current_discount_pct": curr_disc,
                "suggested_dynamic_pct": dynamic_suggested_disc,
                "reason_code": dynamic_reason_code,
                "trigger": dynamic_trigger,
                "sales_vs_expected_pct": sales_vs_expected_pct,
                "coverage_months": cov_months,
                "margin_after_pct": round(compute_margin_pct(list_price, dynamic_suggested_disc, sup_cost), 1),
            })

        # Márgenes actuales y proyectados (sobre costo proveedor y sobre costo puesto)
        eff_next_disc = (
            float(p["manual_discount_pct"])
            if p.get("manual_discount_pct") is not None
            else suggested_disc
        )
        curr_net_price = round(list_price * (1.0 - curr_disc / 100.0), 2)
        next_net_price = round(list_price * (1.0 - eff_next_disc / 100.0), 2)
        curr_margin_sup = round(compute_margin_pct(list_price, curr_disc, sup_cost), 1)
        curr_margin_landed = round(compute_margin_pct(list_price, curr_disc, landed_cost), 1)
        proj_margin_sup = round(compute_margin_pct(list_price, suggested_disc, sup_cost), 1)
        next_margin_sup = round(compute_margin_pct(list_price, eff_next_disc, sup_cost), 1)
        next_margin_landed = round(compute_margin_pct(list_price, eff_next_disc, landed_cost), 1)

        by_product[pid] = {
            "product_id": pid,
            "current_discount_pct": curr_disc,
            "suggested_discount_pct": suggested_disc,
            "next_discount_pct": eff_next_disc,
            "discount_edited": p.get("manual_discount_pct") is not None,
            "dynamic_suggested_discount_pct": dynamic_suggested_disc,
            "dynamic_reason_code": dynamic_reason_code,
            "dynamic_trigger": dynamic_trigger,
            "sales_vs_expected_30d_pct": sales_vs_expected_pct,
            "reason_code": reason_code,
            "maestra_cap_hit": maestra_cap_hit,
            "maestra_margin_violation": status == "Maestra" and list_price > 0 and sup_cost > 0 and next_margin_sup < maestra_min_margin,
            "maestra_discount_violation": status == "Maestra" and eff_next_disc > maestra_max_disc,
            "current_net_price": curr_net_price,
            "next_net_price": next_net_price,
            "current_margin_supplier_pct": curr_margin_sup,
            "current_margin_landed_pct": curr_margin_landed,
            "projected_margin_supplier_pct": proj_margin_sup,
            "next_margin_supplier_pct": next_margin_sup,
            "next_margin_landed_pct": next_margin_landed,
            "price_sensitivity": sensitivity,
            "price_sensitivity_is_estimate": bool(sens_info.get("price_sensitivity_is_estimate", False)),
            "price_sensitivity_source": sens_info.get("price_sensitivity_source", "sin_datos"),
            "sensitivity_pct_per_5pp": sens_info.get("sensitivity_pct_per_5pp"),
            "price_effect_pct": sens_info.get("price_effect_pct"),
            "price_change_before_monthly": sens_info.get("price_change_before_monthly"),
            "price_change_after_monthly": sens_info.get("price_change_after_monthly"),
            "last_price_change_label": sens_info.get("last_price_change_label"),
            "rezagado_days": rezagado_days,
            "rezagado_next_step_date": next_clock_date,
            "rezagado_next_step_pct": next_clock_pct,
            "suggest_outlet": suggest_outlet,
            "projected_coverage_months": proj_cov_months,
            "why_discount": "",
        }

    # --- 4. Impacto del lote actual (para pantalla Promociones antes de programar) ---
    impact_summary = compute_batch_impact(products_by_id, by_product, repl_by_prod)

    # --- 5. Resultado de la promoción anterior contra venta base ---
    prev_promo_result = compute_previous_promotion_result(conn, products_by_id, params, as_of, shared_data=sd)

    snap_days_avail = (
        len({r["snapshot_date"] for r in sd["snap_rows"]})
        if "snap_rows" in sd
        else int(conn.execute("SELECT COUNT(DISTINCT snapshot_date) FROM daily_snapshots").fetchone()[0] or 0)
    )

    return {
        "as_of": as_of.isoformat(),
        "snapshot_days_available": snap_days_avail,
        "by_product": by_product,
        "dynamic_adjustments": dynamic_adjustments,
        "rezagado_clock": rezagado_clock_items,
        "impact_summary": impact_summary,
        "previous_promotion_result": prev_promo_result,
    }


def compute_batch_impact(
    products_by_id: Dict[int, Dict[str, Any]],
    disc_by_prod: Dict[int, Dict[str, Any]],
    repl_by_prod: Dict[int, Dict[str, Any]],
    custom_items: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Calcula cuántos productos suben/bajan/mantienen, margen promedio antes/después e inventario a mover."""
    overrides = {int(i["product_id"]): float(i["discount_pct"]) for i in (custom_items or [])}
    up_cnt = down_cnt = same_cnt = 0
    margins_before: List[float] = []
    margins_after: List[float] = []
    inventory_cost_to_move = 0.0

    for pid, d in disc_by_prod.items():
        if pid not in products_by_id:
            continue
        p = products_by_id[pid]
        r = repl_by_prod.get(pid, {})
        old_d = float(d["current_discount_pct"])
        new_d = overrides.get(pid, float(d["next_discount_pct"]))
        list_p = float(r.get("list_price") or p.get("list_price") or 0.0)
        sup_c = float(r.get("supplier_cost") or p.get("cost") or 0.0)
        landed_c = float(r.get("landed_unit_cost") or sup_c)

        if new_d > old_d + 0.01:
            up_cnt += 1
            inventory_cost_to_move += float(r.get("available_today") or 0.0) * landed_c
        elif new_d < old_d - 0.01:
            down_cnt += 1
        else:
            same_cnt += 1

        if list_p > 0 and sup_c > 0:
            margins_before.append(compute_margin_pct(list_p, old_d, sup_c))
            margins_after.append(compute_margin_pct(list_p, new_d, sup_c))

    return {
        "products_up": up_cnt,
        "products_down": down_cnt,
        "products_unchanged": same_cnt,
        "avg_margin_before_pct": round(sum(margins_before) / len(margins_before), 1) if margins_before else 0.0,
        "avg_margin_after_pct": round(sum(margins_after) / len(margins_after), 1) if margins_after else 0.0,
        "inventory_cost_to_move_mxn": round(inventory_cost_to_move, 2),
    }


def compute_previous_promotion_result(
    conn: sqlite3.Connection,
    products_by_id: Dict[int, Dict[str, Any]],
    params: ParamResolver,
    as_of: date,
    *,
    shared_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Compara venta durante la promoción del ciclo anterior contra venta a descuento base."""
    base_max = float(params("base_discount_max_pct"))
    cycle_start_d = (as_of - timedelta(days=30)).isoformat()
    base_start_d = (as_of - timedelta(days=180)).isoformat()
    sd = shared_data or {}

    if "sales_rows" in sd:
        rows = [
            r
            for r in sd["sales_rows"]
            if r["channel"] == "Tienda"
            and not r["is_return"]
            and r["sale_date"] >= base_start_d
            and (r.get("order_status") or "").strip().lower() != "informativo"
            and ((r.get("discount_valid") is None) or bool(r.get("discount_valid")))
        ]
    else:
        rows = rows_to_dicts(
            conn.execute(
                """
                SELECT product_id, sale_date, units, discount_pct, net_price_unit, unit_cost, price_includes_iva
                FROM sales_history
                WHERE channel = 'Tienda' AND is_return = 0 AND sale_date >= ?
                  AND COALESCE(discount_valid, 1) = 1
                  AND LOWER(COALESCE(order_status, '')) != 'informativo'
                """,
                (base_start_d,),
            ).fetchall()
        )

    promo_units: Dict[int, float] = defaultdict(float)
    promo_disc_sum: Dict[int, float] = defaultdict(float)
    promo_margin: Dict[int, float] = defaultdict(float)
    base_units: Dict[int, float] = defaultdict(float)
    base_months_seen: Dict[int, set] = defaultdict(set)

    for r in rows:
        pid = r["product_id"]
        if pid not in products_by_id:
            continue
        u = float(r["units"] or 0.0)
        d = float(r["discount_pct"] or 0.0)
        margin = u * (float(r["net_price_unit"] or 0.0) - float(r["unit_cost"] or 0.0))
        if r["sale_date"] >= cycle_start_d and d > base_max:
            promo_units[pid] += u
            promo_disc_sum[pid] += d * u
            promo_margin[pid] += margin
        elif d <= base_max:
            base_units[pid] += u
            base_months_seen[pid].add(r["sale_date"][:7])

    items = []
    for pid, pu in promo_units.items():
        p = products_by_id[pid]
        bm = max(1, len(base_months_seen.get(pid, set())) or 5)
        base_monthly = base_units.get(pid, 0.0) / bm
        lift_pct = round(((pu - base_monthly) / base_monthly) * 100.0, 1) if base_monthly > 0 else 100.0
        avg_pd = round(promo_disc_sum[pid] / pu, 1) if pu > 0 else 0.0
        verdict = "Movió inventario" if lift_pct >= 25.0 else "Regaló margen sin levantar venta"
        items.append({
            "product_id": pid,
            "sku": p["sku"],
            "name": p["name"],
            "category": p["category"],
            "promo_discount_pct": avg_pd,
            "promo_units": round(pu, 1),
            "base_monthly_units": round(base_monthly, 1),
            "lift_pct": lift_pct,
            "promo_margin_mxn": round(promo_margin[pid], 2),
            "verdict": verdict,
        })

    items.sort(key=lambda x: x["lift_pct"], reverse=True)
    return {
        "period_label": f"{cycle_start_d} a {as_of.isoformat()}",
        "total_promoted_products": len(items),
        "effective_count": sum(1 for i in items if i["lift_pct"] >= 25.0),
        "ineffective_count": sum(1 for i in items if i["lift_pct"] < 25.0),
        "items": items[:25],
    }
