"""Motor de los 11 Reportes de Análisis y Resumen Mensual (PM Sec. 7.6, Manual Sec. 9).

Reportes incluidos (cada uno con recomendación y filtros para abrir el Panel maestro):
1. patrones_tienda          — Patrones por tienda (categorías, características/estilos, rangos de precio)
2. sensibilidad_precio      — Sensibilidad al precio por producto y tienda
3. efecto_descuento         — Efecto del descuento (venta a base vs agresivo)
4. picos_proyectos          — Picos y proyectos (clasificación e impacto en estadística)
5. nuevo_contra_viejo       — Comparativa nuevo contra viejo a la misma edad de exhibición
6. antiguedad_inventario    — Antigüedad del inventario en pesos a costo sin IVA por tramos
7. rentabilidad_gmroi       — Rentabilidad del inventario GMROI por categoría, proveedor y producto
8. venta_perdida_top        — Venta perdida por quiebres de productos Top
9. desempeno_proveedores    — Desempeño de proveedores (a tiempo, entrega real vs prometida, reparaciones)
10. calidad_sugerido        — Calidad del sugerido contra decisión humana
11. productos_juntos        — Productos que se venden juntos en el mismo folio
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from datetime import date
from itertools import combinations
from typing import Any, Dict, Optional

from db import rows_to_dicts
from engines import ParamResolver, get_as_of_date, json_list, parse_date
from engines.narrative_engine import NarrativeAdapter


def compute_analytics_reports(
    conn: sqlite3.Connection,
    params: ParamResolver,
    sales_result: Dict[str, Any],
    exh_state: Dict[str, Any],
    repl_result: Dict[str, Any],
    disc_result: Dict[str, Any],
    narrative_adapter: Optional[NarrativeAdapter] = None,
    as_of: Optional[date] = None,
    *,
    shared_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Calcula los 11 reportes de Análisis y el Resumen mensual de 5 hallazgos."""
    as_of = as_of or get_as_of_date(conn)
    narrative_adapter = narrative_adapter or NarrativeAdapter()
    sd = shared_data or {}

    products = sd.get("products") if "products" in sd else rows_to_dicts(conn.execute("SELECT * FROM products WHERE archived = 0").fetchall())
    products_by_id = sd.get("products_by_id") if "products_by_id" in sd else {p["id"]: p for p in products}
    suppliers = sd.get("suppliers") if "suppliers" in sd else {s["id"]: s for s in rows_to_dicts(conn.execute("SELECT * FROM suppliers").fetchall())}
    stores = (
        {s["id"]: s for s in sd["stores"]}
        if "stores" in sd
        else {s["id"]: s for s in rows_to_dicts(conn.execute("SELECT * FROM stores WHERE active = 1").fetchall())}
    )

    sales_by_prod = sales_result["by_product"]
    repl_by_prod = repl_result["by_product"]
    disc_by_prod = disc_result["by_product"]

    # === 1. Patrones por tienda ===
    store_cat_sales: Dict[int, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
    store_char_sales: Dict[int, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
    store_price_band: Dict[int, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
    store_total_rev: Dict[int, float] = defaultdict(float)

    peaks_list = sd.get("peaks") if "peaks" in sd else rows_to_dicts(conn.execute("SELECT * FROM sales_peaks ORDER BY created_at DESC").fetchall())
    peaks_cls_by_id = {pk["id"]: pk["classification"] for pk in peaks_list}

    if "sales_rows" in sd:
        from datetime import timedelta
        cutoff_365 = (as_of - timedelta(days=365)).isoformat()
        clean_12m_rows = [
            {**r, "peak_class": peaks_cls_by_id.get(r.get("peak_id"))}
            for r in sd["sales_rows"]
            if r["channel"] == "Tienda"
            and not r["is_return"]
            and (r.get("order_status") or "") != "Informativo"
            and r["sale_date"] >= cutoff_365
        ]
    else:
        clean_12m_rows = rows_to_dicts(
            conn.execute(
                """
                SELECT sh.*, sp.classification AS peak_class
                FROM sales_history sh
                LEFT JOIN sales_peaks sp ON sp.id = sh.peak_id
                WHERE sh.channel = 'Tienda' AND sh.is_return = 0
                  AND COALESCE(sh.order_status, '') != 'Informativo'
                  AND sh.sale_date >= date(?, '-365 days')
                """,
                (as_of.isoformat(),),
            ).fetchall()
        )
    iva_div = 1.0 + float(params("iva_rate") or 0.16)
    base_max = float(params("base_discount_max_pct"))
    agg_min = float(params("aggressive_discount_min_pct"))

    # Distribución real de descuentos (Complemento 11 dic Sec. 3 pág. 4)
    disc_dist_totals = {"sin_descuento": 0.0, "hasta_25": 0.0, "entre_25_y_35": 0.0, "desde_35": 0.0}
    disc_dist_by_cat: Dict[str, Dict[str, float]] = defaultdict(
        lambda: {"sin_descuento": 0.0, "hasta_25": 0.0, "entre_25_y_35": 0.0, "desde_35": 0.0, "total_units": 0.0, "disc_num": 0.0}
    )
    disc_dist_by_store: Dict[int, Dict[str, float]] = defaultdict(
        lambda: {"sin_descuento": 0.0, "hasta_25": 0.0, "entre_25_y_35": 0.0, "desde_35": 0.0, "total_units": 0.0, "disc_num": 0.0}
    )
    disc_dist_by_month: Dict[str, Dict[str, float]] = defaultdict(
        lambda: {"sin_descuento": 0.0, "hasta_25": 0.0, "entre_25_y_35": 0.0, "desde_35": 0.0, "total_units": 0.0, "disc_num": 0.0}
    )
    disc_valid_units_total = 0.0
    disc_weighted_num_total = 0.0

    folio_products: Dict[str, set] = defaultdict(set)
    for sr in clean_12m_rows:
        if sr.get("peak_class") in ("Proyecto", "Atípico", "Sin clasificar"):
            continue
        pid = sr["product_id"]
        if pid not in products_by_id:
            continue
        p = products_by_id[pid]
        sid = sr.get("store_id")
        u = float(sr["units"] or 0.0)
        if u <= 0:
            continue
        iva_factor = (1.0 / iva_div) if sr.get("price_includes_iva") else 1.0
        rev = u * float(sr["net_price_unit"] or 0.0) * iva_factor

        # Distribución de descuentos válidos (solo discount_valid = 1)
        if sr.get("discount_valid", 1) == 1 and sr.get("discount_pct") is not None:
            dp = float(sr["discount_pct"])
            if dp <= 0.001:
                bkt = "sin_descuento"
            elif dp <= base_max:
                bkt = "hasta_25"
            elif dp < agg_min:
                bkt = "entre_25_y_35"
            else:
                bkt = "desde_35"
            disc_dist_totals[bkt] += u
            disc_valid_units_total += u
            disc_weighted_num_total += u * dp

            cat_d = disc_dist_by_cat[p["category"]]
            cat_d[bkt] += u
            cat_d["total_units"] += u
            cat_d["disc_num"] += u * dp

            ym = str(sr["sale_date"])[:7]
            m_d = disc_dist_by_month[ym]
            m_d[bkt] += u
            m_d["total_units"] += u
            m_d["disc_num"] += u * dp

            if sid is not None and sid in stores:
                st_d = disc_dist_by_store[sid]
                st_d[bkt] += u
                st_d["total_units"] += u
                st_d["disc_num"] += u * dp

        if sr.get("folio"):
            folio_products[sr["folio"]].add(pid)
        if sid is None or sid not in stores:
            continue
        store_total_rev[sid] += rev
        store_cat_sales[sid][p["category"]] += rev
        for ch in json_list(p.get("characteristics_json")):
            store_char_sales[sid][str(ch)] += rev
        lp = float(p.get("list_price") or 0.0)
        band = "Económico (<$10k)" if lp < 10000 else ("Medio ($10k–$35k)" if lp < 35000 else "Alto (>$35k)")
        store_price_band[sid][band] += rev

    store_patterns_items = []
    top_store_name = ""
    top_store_sales = 0.0
    for sid, st in stores.items():
        rev = round(store_total_rev.get(sid, 0.0), 2)
        if rev > top_store_sales:
            top_store_sales = rev
            top_store_name = st["name"]
        top_cats = sorted(store_cat_sales[sid].items(), key=lambda x: x[1], reverse=True)[:3]
        top_chars = sorted(store_char_sales[sid].items(), key=lambda x: x[1], reverse=True)[:3]
        top_band = max(store_price_band[sid].items(), key=lambda x: x[1])[0] if store_price_band[sid] else "Sin datos"
        store_patterns_items.append({
            "store_id": sid,
            "store_name": st["name"],
            "format": st["format"],
            "city": st["city"],
            "sales_12m_mxn": rev,
            "top_categories": [{"category": c, "sales_mxn": round(v, 2)} for c, v in top_cats],
            "top_characteristics": [{"characteristic": c, "sales_mxn": round(v, 2)} for c, v in top_chars],
            "dominant_price_band": top_band,
        })

    transfer_opps = sum(
        1
        for lst in exh_state.get("suggested_out_by_store", {}).values()
        for it in lst
        if it.get("action_type") == "traslado_otra_tienda"
    )
    report_patrones = {
        "key": "patrones_tienda",
        "title": "Patrones por tienda",
        "question": "¿Qué categorías, estilos, acabados y rangos de precio rotan en cada tienda y cuáles no?",
        "top_store_name": top_store_name,
        "top_store_sales_mxn": top_store_sales,
        "transfer_opportunities_count": transfer_opps,
        "items": store_patterns_items,
        "recommendation": (
            f"Alinear exhibición de cada formato a sus estilos ganadores y ejecutar {transfer_opps} "
            f"oportunidad(es) de traslado entre tiendas antes de comprar."
        ),
        "panel_filter": {"sort_by": "avg_monthly_sales", "sort_dir": "desc"},
    }

    # === 2. Sensibilidad al precio ===
    sens_counts = defaultdict(int)
    sens_items = []
    sens_estimated_count = 0
    for pid, d in disc_by_prod.items():
        p = products_by_id[pid]
        lbl = d.get("price_sensitivity", "Sin datos")
        sens_counts[lbl] += 1
        is_est = bool(d.get("price_sensitivity_is_estimate", False)) and lbl != "Sin datos"
        if is_est:
            sens_estimated_count += 1
        if lbl != "Sin datos":
            sens_items.append({
                "product_id": pid,
                "sku": p["sku"],
                "name": p["name"],
                "category": p["category"],
                "sensitivity": lbl,
                "is_estimate": is_est,
                "source": d.get("price_sensitivity_source", "sin_datos"),
                "pct_change_per_5pp": d.get("sensitivity_pct_per_5pp"),
                "current_discount_pct": d.get("current_discount_pct"),
                "suggested_discount_pct": d.get("suggested_discount_pct"),
            })
    sens_items.sort(key=lambda x: -(x["pct_change_per_5pp"] or 0.0))
    report_sensibilidad = {
        "key": "sensibilidad_precio",
        "title": "Sensibilidad al precio",
        "question": "¿Qué productos y tiendas venden más cuando sube el descuento, y cuáles no reaccionan?",
        "counts": dict(sens_counts),
        "high_sensitivity_count": sens_counts["Alta"],
        "medium_sensitivity_count": sens_counts["Media"],
        "low_sensitivity_count": sens_counts["Baja"],
        "no_data_count": sens_counts["Sin datos"],
        "estimated_count": sens_estimated_count,
        "has_estimated_sensitivity": sens_estimated_count > 0,
        "snapshot_days_available": disc_result.get("snapshot_days_available", 0),
        "items": sens_items[:30],
        "recommendation": (
            f"Evitar subir descuento en {sens_counts['Baja']} producto(s) con sensibilidad Baja; "
            f"concentrar promociones en los {sens_counts['Alta']} de sensibilidad Alta"
            + (" (primera estimación mensual mientras se acumulan 90 días de foto diaria)." if sens_estimated_count > 0 else ".")
        ),
        "panel_filter": {"price_sensitivity": "Baja"},
    }

    # === 3. Efecto del descuento ===
    eff_items = []
    disc_dep_count = 0
    for pid, s in sales_by_prod.items():
        p = products_by_id[pid]
        if s["units_12m_clean"] <= 0:
            continue
        agg_pct = s["aggressive_discount_share_pct"]
        if agg_pct >= float(params("rotation_discount_driven_share_pct")):
            disc_dep_count += 1
        eff_items.append({
            "product_id": pid,
            "sku": p["sku"],
            "name": p["name"],
            "category": p["category"],
            "units_12m_clean": s["units_12m_clean"],
            "units_12m_base": s["units_12m_base_discount"],
            "units_12m_mid": s.get("units_12m_mid_discount", 0.0),
            "units_12m_aggressive": s["units_12m_aggressive_discount"],
            "aggressive_share_pct": agg_pct,
            "avg_discount_12m": s["avg_discount_12m"],
            "rotation_label": s["rotation_label"],
        })
    eff_items.sort(key=lambda x: (-x["aggressive_share_pct"], -x["units_12m_aggressive"]))

    def _pct_dist(bucket_map: Dict[str, float], tot: float) -> Dict[str, float]:
        if tot <= 0:
            return {"sin_descuento_pct": 0.0, "hasta_25_pct": 0.0, "entre_25_y_35_pct": 0.0, "desde_35_pct": 0.0}
        return {
            "sin_descuento_pct": round(bucket_map["sin_descuento"] / tot * 100.0, 1),
            "hasta_25_pct": round(bucket_map["hasta_25"] / tot * 100.0, 1),
            "entre_25_y_35_pct": round(bucket_map["entre_25_y_35"] / tot * 100.0, 1),
            "desde_35_pct": round(bucket_map["desde_35"] / tot * 100.0, 1),
        }

    discount_distribution = {
        "valid_units_12m": round(disc_valid_units_total, 1),
        "weighted_avg_discount_pct": round(disc_weighted_num_total / disc_valid_units_total, 1) if disc_valid_units_total > 0 else 0.0,
        "overall": _pct_dist(disc_dist_totals, disc_valid_units_total),
        "by_category": sorted(
            [
                {
                    "category": cat_k,
                    "units": round(v["total_units"], 1),
                    "avg_discount_pct": round(v["disc_num"] / v["total_units"], 1) if v["total_units"] > 0 else 0.0,
                    **_pct_dist(v, v["total_units"]),
                }
                for cat_k, v in disc_dist_by_cat.items()
            ],
            key=lambda x: -x["units"],
        ),
        "by_store": [
            {
                "store_id": sid_k,
                "store_name": stores[sid_k]["name"],
                "units": round(v["total_units"], 1),
                "avg_discount_pct": round(v["disc_num"] / v["total_units"], 1) if v["total_units"] > 0 else 0.0,
                **_pct_dist(v, v["total_units"]),
            }
            for sid_k, v in sorted(disc_dist_by_store.items())
            if sid_k in stores
        ],
        "by_month": [
            {
                "month": ym_k,
                "units": round(v["total_units"], 1),
                "avg_discount_pct": round(v["disc_num"] / v["total_units"], 1) if v["total_units"] > 0 else 0.0,
                **_pct_dist(v, v["total_units"]),
            }
            for ym_k, v in sorted(disc_dist_by_month.items())
        ],
    }
    report_efecto = {
        "key": "efecto_descuento",
        "title": "Efecto del descuento",
        "question": "¿En qué meses un producto rotó por su descuento y no por sí mismo?",
        "discount_dependent_count": disc_dep_count,
        "discount_distribution": discount_distribution,
        "items": eff_items[:30],
        "recommendation": (
            f"Revisar precio de lista o salida en {disc_dep_count} producto(s) que dependen de descuento agresivo (≥35%); "
            f"no proyectar esas unidades como demanda base."
        ),
        "panel_filter": {"rotation_label": "Rota con descuento"},
    }

    # === 4. Picos y proyectos ===
    peaks = peaks_list
    b2b_total = sum(s["b2b_rev_12m"] for s in sales_by_prod.values())
    peaks_excluded_mxn = sum(
        float(pk["magnitude_amount"] or 0.0)
        for pk in peaks
        if pk["classification"] in ("Proyecto", "Atípico", "Sin clasificar")
    )
    unclassified_cnt = sum(1 for pk in peaks if pk["classification"] == "Sin clasificar")
    peak_items = []
    for pk in peaks:
        p = products_by_id.get(pk.get("product_id"))
        peak_items.append({
            "peak_id": pk["id"],
            "product_id": pk.get("product_id"),
            "sku": p["sku"] if p else "",
            "product_name": p["name"] if p else pk["model_name"],
            "folio": pk["folio"],
            "period_ym": pk["period_ym"],
            "detection_type": pk["detection_type"],
            "magnitude_units": pk["magnitude_units"],
            "magnitude_amount_mxn": pk["magnitude_amount"],
            "classification": pk["classification"],
            "excluded_from_stats": pk["classification"] in ("Proyecto", "Atípico", "Sin clasificar"),
            "notes": pk["notes"],
        })
    report_picos = {
        "key": "picos_proyectos",
        "title": "Picos y proyectos",
        "question": "¿Qué ventas inusuales hubo, cómo se clasificaron y cuánto pesaban en la estadística?",
        "total_peaks": len(peaks),
        "unclassified_count": unclassified_cnt,
        "excluded_peaks_mxn": round(peaks_excluded_mxn, 2),
        "b2b_channel_mxn_12m": round(b2b_total, 2),
        "items": peak_items,
        "recommendation": (
            f"Clasificar {unclassified_cnt} pico(s) pendiente(s) antes del cierre de compra para evitar distorsiones."
            if unclassified_cnt > 0
            else "Todos los picos están clasificados; la estadística de tienda está limpia."
        ),
        "panel_filter": {"alert": "Pico por clasificar"},
    }

    # === 5. Nuevo contra viejo ===
    sub_comps = list(exh_state.get("substitute_comparisons", {}).values())
    better_c = sum(1 for c in sub_comps if c["rating"] == "mejor")
    worse_c = sum(1 for c in sub_comps if c["rating"] == "peor")
    report_nuevo_viejo = {
        "key": "nuevo_contra_viejo",
        "title": "Nuevo contra viejo",
        "question": "¿Cada sustitución salió mejor, igual o peor que el producto que reemplazó?",
        "total_substitutions": len(sub_comps),
        "better_count": better_c,
        "equal_count": len(sub_comps) - better_c - worse_c,
        "worse_count": worse_c,
        "items": sub_comps,
        "recommendation": (
            f"Revisar {worse_c} sustitución(es) con desempeño peor al modelo anterior para ajustar exhibición o precio."
            if worse_c > 0
            else "Las sustituciones activas igualan o superan al producto anterior."
        ),
        "panel_filter": {"has_substitute": True},
    }

    # === 6. Antigüedad del inventario ===
    buckets_cfg = params("aging_buckets_days") or [90, 180, 365]
    b1, b2, b3 = int(buckets_cfg[0]), int(buckets_cfg[1]), int(buckets_cfg[2])
    bucket_totals = {f"0-{b1}d": 0.0, f"{b1+1}-{b2}d": 0.0, f"{b2+1}-{b3}d": 0.0, f">{b3}d": 0.0}
    aging_items = []
    for pid, p in products_by_id.items():
        r = repl_by_prod[pid]
        phys = float(r.get("total_physical_sellable") or 0.0) + float(r.get("rezagados_qty") or 0.0)
        if phys <= 0:
            continue
        inv_cost = round(phys * float(r["landed_unit_cost"]), 2)
        ref_dt = parse_date(p.get("first_exhibition_date")) or parse_date(p.get("created_at"))
        age_d = max(0, (as_of - ref_dt).days) if ref_dt else 120
        if age_d <= b1:
            bkey = f"0-{b1}d"
        elif age_d <= b2:
            bkey = f"{b1+1}-{b2}d"
        elif age_d <= b3:
            bkey = f"{b2+1}-{b3}d"
        else:
            bkey = f">{b3}d"
        bucket_totals[bkey] = round(bucket_totals[bkey] + inv_cost, 2)
        aging_items.append({
            "product_id": pid,
            "sku": p["sku"],
            "name": p["name"],
            "category": p["category"],
            "age_days": age_d,
            "bucket": bkey,
            "units": int(round(phys)),
            "inventory_cost_mxn": inv_cost,
            "coverage_months": r.get("coverage_months"),
        })
    aging_items.sort(key=lambda x: (-x["age_days"], -x["inventory_cost_mxn"]))
    total_aging_cost = round(sum(bucket_totals.values()), 2)
    over_180 = round(bucket_totals[f"{b2+1}-{b3}d"] + bucket_totals[f">{b3}d"], 2)
    report_antiguedad = {
        "key": "antiguedad_inventario",
        "title": "Antigüedad del inventario",
        "question": "¿Cuánto dinero hay en inventario de 0 a 90 días, 91 a 180, 181 a 365 y más de un año?",
        "buckets_mxn": bucket_totals,
        "total_cost": total_aging_cost,
        "over_180_days_cost": over_180,
        "items": aging_items[:30],
        "recommendation": (
            f"Acelerar salida de ${over_180:,.0f} (costo puesto sin IVA) con más de {b2} días mediante lista de liberación y reloj de rezagados."
        ),
        "panel_filter": {"alert": "Sobrestock"},
    }

    # === 7. Rentabilidad del inventario (GMROI) y ventas bajo costo ===
    gmroi_by_cat: Dict[str, Dict[str, float]] = defaultdict(lambda: {"margin_12m": 0.0, "inv_cost": 0.0})
    gmroi_by_sup: Dict[str, Dict[str, float]] = defaultdict(lambda: {"margin_12m": 0.0, "inv_cost": 0.0})
    gmroi_products = []
    below_cost_items = []
    below_cost_total_lines = 0
    below_cost_total_units = 0.0
    below_cost_total_loss = 0.0
    for pid, p in products_by_id.items():
        s = sales_by_prod[pid]
        r = repl_by_prod[pid]
        inv_c = float(r.get("total_physical_sellable") or 0.0) * float(r["landed_unit_cost"])
        m12 = float(s.get("margin_generated_12m") or 0.0)
        gmroi = round(m12 / inv_c, 2) if inv_c > 0 else 0.0
        cat = p["category"]
        sname = suppliers.get(p["supplier_id"], {}).get("name", "")
        gmroi_by_cat[cat]["margin_12m"] += m12
        gmroi_by_cat[cat]["inv_cost"] += inv_c
        gmroi_by_sup[sname]["margin_12m"] += m12
        gmroi_by_sup[sname]["inv_cost"] += inv_c
        gmroi_products.append({
            "product_id": pid,
            "sku": p["sku"],
            "name": p["name"],
            "category": cat,
            "supplier_name": sname,
            "margin_12m_mxn": round(m12, 2),
            "real_margin_pct_12m": s.get("real_margin_pct_12m"),
            "real_margin_landed_pct_12m": s.get("real_margin_landed_pct_12m"),
            "inventory_cost_mxn": round(inv_c, 2),
            "gmroi": gmroi,
            "performance_label": s["performance_label"],
        })
        bc_lines = int(s.get("below_cost_lines_12m") or 0)
        if bc_lines > 0:
            bc_u = float(s.get("below_cost_units_12m") or 0.0)
            bc_loss = float(s.get("below_cost_loss_mxn_12m") or 0.0)
            below_cost_total_lines += bc_lines
            below_cost_total_units += bc_u
            below_cost_total_loss += bc_loss
            below_cost_items.append({
                "product_id": pid,
                "sku": p["sku"],
                "name": p["name"],
                "category": cat,
                "supplier_name": sname,
                "lines_12m": bc_lines,
                "units_12m": round(bc_u, 1),
                "loss_mxn_12m": round(bc_loss, 2),
                "real_margin_pct_12m": s.get("real_margin_pct_12m"),
            })
    gmroi_products.sort(key=lambda x: -x["gmroi"])
    below_cost_items.sort(key=lambda x: (-x["loss_mxn_12m"], -x["lines_12m"]))
    cat_gmroi_list = sorted(
        [
            {
                "category": c,
                "margin_12m_mxn": round(v["margin_12m"], 2),
                "inventory_cost_mxn": round(v["inv_cost"], 2),
                "gmroi": round(v["margin_12m"] / v["inv_cost"], 2) if v["inv_cost"] > 0 else 0.0,
            }
            for c, v in gmroi_by_cat.items()
        ],
        key=lambda x: -x["gmroi"],
    )
    sup_gmroi_list = sorted(
        [
            {
                "supplier_name": s,
                "margin_12m_mxn": round(v["margin_12m"], 2),
                "inventory_cost_mxn": round(v["inv_cost"], 2),
                "gmroi": round(v["margin_12m"] / v["inv_cost"], 2) if v["inv_cost"] > 0 else 0.0,
            }
            for s, v in gmroi_by_sup.items()
        ],
        key=lambda x: -x["gmroi"],
    )
    report_gmroi = {
        "key": "rentabilidad_gmroi",
        "title": "Rentabilidad del inventario (GMROI)",
        "question": "¿Cuánto margen genera cada peso invertido en inventario, por categoría, proveedor y producto?",
        "by_category": cat_gmroi_list,
        "by_supplier": sup_gmroi_list,
        "below_cost_sales": {
            "total_lines": below_cost_total_lines,
            "total_units": round(below_cost_total_units, 1),
            "total_loss_mxn": round(below_cost_total_loss, 2),
            "products_affected": len(below_cost_items),
            "items": below_cost_items[:30],
        },
        "items": gmroi_products[:30],
        "recommendation": (
            f"Priorizar capital hacia {cat_gmroi_list[0]['category']} (GMROI {cat_gmroi_list[0]['gmroi']:.2f}x) "
            f"y reducir inventario en categorías con retorno menor a 1.0x."
            + (f" Revisar {below_cost_total_lines} línea(s) vendidas bajo costo." if below_cost_total_lines > 0 else "")
            if cat_gmroi_list
            else "Sin datos suficientes de inventario."
        ),
        "panel_filter": {"performance_label": "Lastre"},
    }

    # === 8. Venta perdida por quiebres de Top ===
    lost_items = []
    total_lost_mxn = 0.0
    for pid, s in sales_by_prod.items():
        if not s["is_top"]:
            continue
        if s["stockout_days_6m"] > 0 or s["stockout_notices_units"] > 0 or repl_by_prod[pid]["available_today"] <= 0:
            p = products_by_id[pid]
            lost_m = float(s["lost_sales_mxn_6m"] or 0.0)
            total_lost_mxn += lost_m
            lost_items.append({
                "product_id": pid,
                "sku": p["sku"],
                "name": p["name"],
                "category": p["category"],
                "stockout_days": s["stockout_days_6m"],
                "stockout_notices_units": s["stockout_notices_units"],
                "lost_units": s["lost_sales_units_6m"],
                "lost_sales_mxn": round(lost_m, 2),
                "available_today": repl_by_prod[pid]["available_today"],
                "suggested_order_qty": repl_by_prod[pid]["suggested_order_qty"],
            })
    lost_items.sort(key=lambda x: -x["lost_sales_mxn"])
    report_venta_perdida = {
        "key": "venta_perdida_top",
        "title": "Venta perdida por quiebres de Top",
        "question": "¿Cuánto se dejó de vender por quiebres de productos Top?",
        "total_lost_sales_mxn": round(total_lost_mxn, 2),
        "affected_top_count": len(lost_items),
        "items": lost_items,
        "recommendation": (
            f"Autorizar de inmediato resurtido para los {len(lost_items)} productos Top con quiebre "
            f"(${total_lost_mxn:,.0f} en venta perdida estimada sin IVA)."
        ),
        "panel_filter": {"is_top": True, "only_red": True},
    }

    # === 9. Desempeño de proveedores ===
    all_pos = rows_to_dicts(conn.execute("SELECT * FROM purchase_orders").fetchall())
    sup_perf: Dict[int, Dict[str, Any]] = {}
    for sid, sup in suppliers.items():
        sup_perf[sid] = {
            "supplier_id": sid,
            "supplier_name": sup["name"],
            "origin": sup.get("origin") or "Sin definir",
            "supplier_type": sup.get("supplier_type") or "Producto",
            "conditions_status": sup.get("conditions_status") or "OK",
            "orders_total": 0,
            "orders_received": 0,
            "orders_on_time": 0,
            "orders_overdue_open": 0,
            "orders_overdue_90_open": 0,
            "promised_lead_days_list": [],
            "actual_lead_days_list": [],
            "measured_lead_time_days": sup.get("measured_lead_time_days"),
            "repair_pieces": 0,
        }

    ex90_days = int(params("exclude_po_overdue_days"))
    for po in all_pos:
        sid = po["supplier_id"]
        if sid not in sup_perf:
            continue
        sp = sup_perf[sid]
        sp["orders_total"] += 1
        ord_d = parse_date(po["order_date"])
        orig_d = parse_date(po["original_promised_date"])
        curr_d = parse_date(po["current_promised_date"])
        rec_d = parse_date(po["received_date"])
        if ord_d and orig_d:
            sp["promised_lead_days_list"].append((orig_d - ord_d).days)
        if po["status"] == "received" and rec_d:
            sp["orders_received"] += 1
            if ord_d:
                sp["actual_lead_days_list"].append((rec_d - ord_d).days)
            if orig_d and rec_d <= orig_d:
                sp["orders_on_time"] += 1
        elif po["status"] in ("open", "partial") and curr_d and curr_d < as_of:
            days_o = (as_of - curr_d).days
            sp["orders_overdue_open"] += 1
            if days_o > ex90_days:
                sp["orders_overdue_90_open"] += 1

    for pid, p in products_by_id.items():
        sid = p["supplier_id"]
        if sid in sup_perf:
            sup_perf[sid]["repair_pieces"] += int(round(exh_state["repair_qty_by_product"].get(pid, 0.0)))

    sup_items = []
    on_time_rates = []
    for sp in sup_perf.values():
        prom_avg = round(sum(sp["promised_lead_days_list"]) / len(sp["promised_lead_days_list"]), 1) if sp["promised_lead_days_list"] else None
        act_avg = (
            round(sum(sp["actual_lead_days_list"]) / len(sp["actual_lead_days_list"]), 1)
            if sp["actual_lead_days_list"]
            else sp["measured_lead_time_days"]
        )
        if sp["orders_received"] > 0:
            ot_pct: Optional[float] = round(sp["orders_on_time"] / sp["orders_received"] * 100.0, 1)
            on_time_rates.append(ot_pct)
        elif sp["orders_overdue_open"] > 0:
            ot_pct = 0.0
            on_time_rates.append(ot_pct)
        else:
            ot_pct = None
        sup_items.append({
            "supplier_id": sp["supplier_id"],
            "supplier_name": sp["supplier_name"],
            "origin": sp["origin"],
            "supplier_type": sp["supplier_type"],
            "conditions_status": sp["conditions_status"],
            "orders_total": sp["orders_total"],
            "orders_received": sp["orders_received"],
            "on_time_pct": ot_pct,
            "promised_lead_days": prom_avg,
            "actual_lead_days": act_avg,
            "orders_overdue_open": sp["orders_overdue_open"],
            "orders_overdue_90_open": sp["orders_overdue_90_open"],
            "repair_pieces": sp["repair_pieces"],
        })
    sup_items.sort(
        key=lambda x: (
            -x["orders_overdue_90_open"],
            -x["orders_overdue_open"],
            1 if x["on_time_pct"] is None else 0,
            x["on_time_pct"] if x["on_time_pct"] is not None else 999.0,
            x["supplier_name"],
        )
    )
    tot_over = sum(s["orders_overdue_open"] for s in sup_items)
    tot_over_90 = sum(s["orders_overdue_90_open"] for s in sup_items)
    report_proveedores = {
        "key": "desempeno_proveedores",
        "title": "Desempeño de proveedores",
        "question": "¿Quién entrega a tiempo, completo y sin reparaciones? ¿Cuál es su tiempo de entrega real contra el prometido?",
        "avg_on_time_pct": round(sum(on_time_rates) / len(on_time_rates), 1) if on_time_rates else 0.0,
        "overdue_orders_count": tot_over,
        "overdue_90_count": tot_over_90,
        "items": sup_items,
        "recommendation": (
            f"Dar seguimiento a {tot_over} orden(es) atrasada(s) ({tot_over_90} vencidas >{ex90_days} días) "
            f"y ajustar tiempos de entrega reales en proveedores con desvío."
        ),
        "panel_filter": {"alert": "Orden vencida más de 90 días"},
    }

    # === 10. Calidad del sugerido contra decisión humana ===
    prop_lines = rows_to_dicts(conn.execute("SELECT * FROM order_proposal_lines").fetchall())
    qual_items = []
    for pid, p in products_by_id.items():
        if p.get("manual_order_qty") is not None:
            sug = int(repl_by_prod[pid]["suggested_order_qty"])
            hum = int(round(float(p["manual_order_qty"])))
            qual_items.append({
                "source": "panel_en_curso",
                "product_id": pid,
                "sku": p["sku"],
                "name": p["name"],
                "suggested_qty": sug,
                "human_qty": hum,
                "diff_qty": hum - sug,
                "edited_by": p.get("manual_order_qty_by"),
                "reason": p.get("manual_order_reason") or "",
            })
    for pl in prop_lines:
        p = products_by_id.get(pl["product_id"])
        if not p:
            continue
        sug = int(round(float(pl["suggested_qty"] or 0)))
        hum = int(round(float(pl["approved_qty"] if pl["approved_qty"] is not None else pl["requested_qty"] or 0)))
        if sug != hum:
            qual_items.append({
                "source": f"pedido_#{pl['proposal_id']}",
                "product_id": p["id"],
                "sku": p["sku"],
                "name": p["name"],
                "suggested_qty": sug,
                "human_qty": hum,
                "diff_qty": hum - sug,
                "edited_by": pl.get("edited_by") or "",
                "reason": pl.get("line_reason") or "",
            })
    modified_unique_prods = len({it["product_id"] for it in qual_items if it.get("product_id") in products_by_id})
    exact_match_pct = round(
        max(0.0, min(100.0, (1.0 - modified_unique_prods / max(1, len(products_by_id))) * 100.0)),
        1,
    )
    report_calidad = {
        "key": "calidad_sugerido",
        "title": "Calidad del sugerido",
        "question": "¿En qué se diferenció la decisión de compras del sugerido del sistema, y quién tuvo razón?",
        "modified_lines_count": len(qual_items),
        "acceptance_rate_pct": exact_match_pct,
        "items": qual_items[:30],
        "recommendation": (
            f"Revisar las {len(qual_items)} diferencia(s) entre el sugerido y la decisión de compras "
            f"en la junta mensual para afinar parámetros."
            if qual_items
            else "Sin diferencias registradas todavía entre sugerido y decisión humana."
        ),
        "panel_filter": {"edited_only": True},
    }

    # === 11. Productos que se venden juntos ===
    pair_counts: Dict[tuple, int] = defaultdict(int)
    for folio, pids_set in folio_products.items():
        if len(pids_set) < 2 or len(pids_set) > 12:
            continue
        for a, b in combinations(sorted(pids_set), 2):
            pair_counts[(a, b)] += 1

    together_items = []
    for (a, b), cnt in sorted(pair_counts.items(), key=lambda x: -x[1])[:20]:
        pa, pb = products_by_id[a], products_by_id[b]
        together_items.append({
            "product_a_id": a,
            "product_a_sku": pa["sku"],
            "product_a_name": pa["name"],
            "product_b_id": b,
            "product_b_sku": pb["sku"],
            "product_b_name": pb["name"],
            "co_occurrences_folios": cnt,
            "same_set": bool(pa.get("set_number") and pa.get("set_number") == pb.get("set_number")),
        })
    report_juntos = {
        "key": "productos_juntos",
        "title": "Productos que se venden juntos",
        "question": "¿Qué sillas salen con qué mesa, qué buró con qué cabecera? Sirve para exhibir y pedir en conjunto.",
        "pairs_detected": len(together_items),
        "items": together_items,
        "recommendation": (
            f"Exhibir y resurtir en conjunto los {min(5, len(together_items))} pares con mayor co-venta en piso."
            if together_items
            else "Se requieren más folios combinados para identificar pares frecuentes."
        ),
        "panel_filter": {"is_set": True},
    }

    reports = {
        "patrones_tienda": report_patrones,
        "sensibilidad_precio": report_sensibilidad,
        "efecto_descuento": report_efecto,
        "picos_proyectos": report_picos,
        "nuevo_contra_viejo": report_nuevo_viejo,
        "antiguedad_inventario": report_antiguedad,
        "rentabilidad_gmroi": report_gmroi,
        "venta_perdida_top": report_venta_perdida,
        "desempeno_proveedores": report_proveedores,
        "calidad_sugerido": report_calidad,
        "productos_juntos": report_juntos,
    }

    # Resumen mensual de 5 hallazgos (con alias para narrative_engine)
    findings = narrative_adapter.format_monthly_summary(
        {
            "venta_perdida": report_venta_perdida,
            "antiguedad_inventario": report_antiguedad,
            "efecto_descuento": report_efecto,
            "sensibilidad_precio": report_sensibilidad,
            "patrones_por_tienda": report_patrones,
            "desempeno_proveedores": report_proveedores,
        },
        params,
    )

    return {
        "as_of": as_of.isoformat(),
        "monthly_summary": {
            "period": as_of.strftime("%Y-%m"),
            "findings": findings,
        },
        "reports": reports,
    }
