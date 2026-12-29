"""Motor de Venta limpia, Estacionalidad, Top por subcategoría y Etiquetas (PM Sec. 9.1, 9.2, 16).

Reglas implementadas:
- Venta limpia: canal Tienda neto devoluciones, excluye Proyecto/Atípico/Sin clasificar
  y excluye ventas sobre pedido (`is_special_order=1`) SOLO para demanda de resurtido
  (sí cuentan para Top, análisis comercial y presupuesto, PM Sec. 16 p. 22).
- Detección automática de picos: folio >= $1M, >= 10 piezas mismo modelo o >= 20 sillas/bancos,
  mes > 2.5x promedio 6m.
- Separación de descuento base (<= 25%) vs descuento agresivo (>= 35%).
- Venta últimos 6 meses y promedio mensual excluyendo meses completos sin stock.
- Demanda calculada por modelo y repartida a claves vigentes por participación 6m
  (excluye Sustituto, Rezagado, Outlet, Baja).
- Ponderación 50% (3m) / 30% (6m) / 20% (año anterior).
- Estacionalidad de 24 meses con respaldo a parámetros de estacionalidad por defecto.
- Piezas por mes exhibido (6m y 12m) con mínimo 90 días en piso o "muestra insuficiente".
- Top por subcategoría (2-8, 60% unidades acumuladas, >= 1 ud/mes, excluye Rota con descuento,
  respeta Top fijado a mano).
- Etiqueta de rotación y Etiqueta de desempeño (Estrella, Vaca, Joya, Lastre, Promesa, Sin clasificar).
- Sin venta diaria visible: todas las salidas públicas son mensuales (`_internal_daily_demand` es interno).
"""

from __future__ import annotations

import bisect
import sqlite3
import statistics
from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

from db import rows_to_dicts
from engines import (
    STORE_STATS_EXCLUDED_CATEGORIES,
    ParamResolver,
    get_as_of_date,
    parse_date,
    shift_year_month,
    ym_str,
)
from engines.category_engine import resolve_product_category

EXCLUDED_PEAK_CLASSIFICATIONS = {"Proyecto", "Atípico", "Sin clasificar"}
NO_DEMAND_SHARE_STATUSES = {"Sustituto", "Rezagado", "Outlet", "Baja"}
CHAIR_KEYWORDS = ("silla", "banco", "taburete")


def _model_group_key(product: Dict[str, Any]) -> str:
    """Clave de agrupación por modelo sin fusionar SKUs con `model_name` vacío."""
    raw = (product.get("model_name") or "").strip()
    if not raw:
        return f"__sku__:{product['sku']}"
    return raw


def _is_chair_or_stool(product: Dict[str, Any]) -> bool:
    text = " ".join(
        str(product.get(k) or "").lower()
        for k in ("name", "catalog_subcategory", "category", "model_name")
    )
    return any(kw in text for kw in CHAIR_KEYWORDS)


def _percentile_rank_sorted(value: float, sorted_pop: List[float]) -> float:
    n = len(sorted_pop)
    if n == 0:
        return 50.0
    if n == 1:
        return 100.0 if value > 0 else 0.0
    less_or_eq = bisect.bisect_right(sorted_pop, value)
    return round((less_or_eq / n) * 100.0, 1)


def _build_month_keys(as_of: date, count: int) -> List[str]:
    """Devuelve `count` etiquetas YYYY-MM en orden cronológico terminando en el mes de `as_of`."""
    # Si estamos a principios de mes (<15), incluimos el mes en curso o los últimos `count` cerrados;
    # como el corte es 10-dic-2026 y hay ventas hasta 10-dic-2026, los 6 meses cerrados son Jun-Nov 2026
    # y si dic tiene ventas también se capturan en ventanas rodantes; para las 6 columnas mensuales
    # usamos los últimos 6 meses cerrados (PM Sec. 19: "12 meses a noviembre de 2026").
    end_y, end_m = shift_year_month(as_of.year, as_of.month, -1) if as_of.day < 25 else (as_of.year, as_of.month)
    months = []
    for offset in range(-(count - 1), 1):
        y, m = shift_year_month(end_y, end_m, offset)
        months.append(ym_str(y, m))
    return months


def detect_unlinked_peaks(
    sales_rows: List[Dict[str, Any]],
    products_by_id: Dict[int, Dict[str, Any]],
    peaks_by_id: Dict[int, Dict[str, Any]],
    params: ParamResolver,
) -> Dict[int, str]:
    """Detecta partidas con condiciones de pico aunque no tengan `peak_id` registrado en BD.

    Retorna `{sale_row_id: detection_type}` para filas que cumplen reglas PM Sec. 9.1 #3.
    """
    folio_amount_limit = float(params("peak_folio_amount_mxn"))
    units_general_limit = int(params("peak_folio_units_general"))
    units_chairs_limit = int(params("peak_folio_units_chairs"))
    iva_rate = float(params("iva_rate"))

    folio_totals: Dict[str, float] = defaultdict(float)
    folio_model_units: Dict[Tuple[str, str], float] = defaultdict(float)
    folio_model_chair: Dict[Tuple[str, str], bool] = {}

    for row in sales_rows:
        if row["channel"] != "Tienda" or row["is_return"]:
            continue
        if (row.get("order_status") or "").strip().lower() == "informativo":
            continue
        if row.get("peak_id"):
            continue
        folio = row["folio"]
        units = float(row["units"] or 0.0)
        if units <= 0:
            continue
        prod = products_by_id.get(row["product_id"], {})
        model = _model_group_key(prod) if prod else str(row["product_id"])
        price_mult = 1.0 if row.get("price_includes_iva") else (1.0 + iva_rate)
        folio_totals[folio] += units * float(row["net_price_unit"] or 0.0) * price_mult
        folio_model_units[(folio, model)] += units
        folio_model_chair[(folio, model)] = _is_chair_or_stool(prod)

    detected: Dict[int, str] = {}
    for row in sales_rows:
        if row["channel"] != "Tienda" or row["is_return"] or row.get("peak_id"):
            continue
        if (row.get("order_status") or "").strip().lower() == "informativo":
            continue
        folio = row["folio"]
        prod = products_by_id.get(row["product_id"], {})
        model = _model_group_key(prod) if prod else str(row["product_id"])
        if folio_totals[folio] >= folio_amount_limit:
            detected[row["id"]] = "folio_monto"
            continue
        limit = units_chairs_limit if folio_model_chair.get((folio, model)) else units_general_limit
        if folio_model_units[(folio, model)] >= limit:
            detected[row["id"]] = "folio_piezas"
    return detected


def build_single_product_chart_24m(
    conn: sqlite3.Connection,
    product_id: int,
    params: ParamResolver,
    as_of: Optional[date] = None,
) -> List[Dict[str, Any]]:
    """Construye la serie de 24 meses para la ficha de UN solo producto (<3 ms, solo lectura)."""
    as_of = as_of or get_as_of_date(conn)
    months_24 = _build_month_keys(as_of, 24)
    months_set = set(months_24)
    prod = conn.execute("SELECT current_discount_pct FROM products WHERE id = ?", (product_id,)).fetchone()
    default_disc = float(prod["current_discount_pct"] or 20.0) if prod else 20.0

    # Ventas del producto (excluyendo Informativo)
    sales = conn.execute(
        """
        SELECT sh.sale_date, sh.units, sh.discount_pct, sh.discount_valid,
               sh.channel, sh.is_return, sh.order_status, sh.store_id, sh.source,
               sp.classification AS peak_class
        FROM sales_history sh
        LEFT JOIN sales_peaks sp ON sp.id = sh.peak_id
        WHERE sh.product_id = ?
        """,
        (product_id,),
    ).fetchall()

    m_clean: Dict[str, float] = defaultdict(float)
    m_excl: Dict[str, float] = defaultdict(float)
    m_dwsum: Dict[str, float] = defaultdict(float)
    m_dunits: Dict[str, float] = defaultdict(float)
    m_peak: Dict[str, str] = {}

    for r in sales:
        ym = str(r["sale_date"])[:7]
        if ym not in months_set:
            continue
        if (r["order_status"] or "").strip().lower() == "informativo":
            continue
        raw_u = float(r["units"] or 0.0)
        u = -abs(raw_u) if (r["is_return"] and raw_u > 0) else raw_u
        if r["channel"] == "Proyecto" or (r["source"] == "paso2_ventas" and r["store_id"] is None):
            m_excl[ym] += max(0.0, u)
            continue
        pcls = r["peak_class"]
        if pcls:
            m_peak[ym] = f"Pico ({pcls})"
        if pcls in EXCLUDED_PEAK_CLASSIFICATIONS:
            m_excl[ym] += max(0.0, u)
            continue
        m_clean[ym] += u
        disc_ok = (r["discount_valid"] is None) or bool(r["discount_valid"])
        if u > 0 and disc_ok:
            m_dwsum[ym] += float(r["discount_pct"] or 0.0) * u
            m_dunits[ym] += u

    # Fotos diarias del producto (solo si existen para este product_id)
    snaps = conn.execute(
        """
        SELECT ds.snapshot_date, ds.qty_physical, ds.qty_reserved, ds.discount_pct,
               l.is_sellable, l.location_type
        FROM daily_snapshots ds
        JOIN locations l ON l.id = ds.location_id
        WHERE ds.product_id = ?
        """,
        (product_id,),
    ).fetchall()

    day_avail: Dict[str, float] = defaultdict(float)
    snap_dates_ym: Dict[str, set] = defaultdict(set)
    floor_ym: Dict[str, int] = defaultdict(int)
    disc_ym: Dict[str, List[float]] = defaultdict(list)
    for sr in snaps:
        sdate = str(sr["snapshot_date"])
        ym = sdate[:7]
        if ym not in months_set:
            continue
        snap_dates_ym[ym].add(sdate)
        disc_ym[ym].append(float(sr["discount_pct"] or 0.0))
        if sr["is_sellable"]:
            day_avail[sdate] += max(0.0, float(sr["qty_physical"] or 0.0) - float(sr["qty_reserved"] or 0.0))
        if sr["location_type"] == "store_floor" and float(sr["qty_physical"] or 0.0) > 0:
            floor_ym[ym] += 1

    chart = []
    for ym in months_24:
        u_c = round(max(0.0, m_clean.get(ym, 0.0)), 2)
        u_e = round(max(0.0, m_excl.get(ym, 0.0)), 2)
        if m_dunits.get(ym, 0.0) > 0:
            d_avg = round(m_dwsum[ym] / m_dunits[ym], 1)
        elif disc_ym.get(ym):
            d_avg = round(sum(disc_ym[ym]) / len(disc_ym[ym]), 1)
        else:
            d_avg = default_disc
        dates_s = snap_dates_ym.get(ym, set())
        has_snap = len(dates_s) >= 15
        no_stock = has_snap and all(day_avail.get(d, 0.0) <= 0.0 for d in dates_s) and u_c <= 0.0
        no_exh = has_snap and floor_ym.get(ym, 0) == 0
        pk_lbl = m_peak.get(ym)
        chart.append({
            "month": ym,
            "units_clean": u_c,
            "units_excluded": u_e,
            "discount_pct": d_avg,
            "no_stock": no_stock,
            "no_exhibition": no_exh,
            "has_peak": pk_lbl is not None,
            "peak_label": pk_lbl,
        })
    return chart


def compute_sales_engine(
    conn: sqlite3.Connection,
    params: ParamResolver,
    as_of: Optional[date] = None,
    *,
    shared_data: Optional[Dict[str, Any]] = None,
    include_chart_24m: bool = True,
) -> Dict[str, Any]:
    """Ejecuta el motor de venta limpia, estacionalidad, Top y etiquetas de rotación/desempeño."""
    as_of = as_of or get_as_of_date(conn)
    days_per_month = float(params("days_per_month"))
    sd = shared_data or {}

    products = sd.get("products") if "products" in sd else rows_to_dicts(conn.execute("SELECT * FROM products WHERE archived = 0").fetchall())
    products_by_id = sd.get("products_by_id") if "products_by_id" in sd else {p["id"]: p for p in products}

    subcats = sd.get("subcats") if "subcats" in sd else rows_to_dicts(conn.execute("SELECT * FROM top_subcategories").fetchall())
    subcats_by_id = {s["id"]: s for s in subcats}

    stores = sd.get("stores") if "stores" in sd else rows_to_dicts(conn.execute("SELECT * FROM stores WHERE active = 1").fetchall())
    stores_by_id = {s["id"]: s for s in stores}

    locations = sd.get("locations") if "locations" in sd else rows_to_dicts(conn.execute("SELECT * FROM locations WHERE active = 1").fetchall())
    locs_by_id = {l["id"]: l for l in locations}
    sellable_loc_ids = {l["id"] for l in locations if l["is_sellable"]}
    floor_loc_to_store = {
        l["id"]: l["store_id"] for l in locations if l["location_type"] == "store_floor" and l["store_id"]
    }

    peaks = sd.get("peaks") if "peaks" in sd else rows_to_dicts(conn.execute("SELECT * FROM sales_peaks").fetchall())
    peaks_by_id = {pk["id"]: pk for pk in peaks}

    sales_rows = (
        sd["sales_rows"]
        if "sales_rows" in sd
        else rows_to_dicts(
            conn.execute(
                """
                SELECT sh.* FROM sales_history sh
                JOIN products p ON p.id = sh.product_id
                WHERE p.archived = 0
                ORDER BY sh.sale_date
                """
            ).fetchall()
        )
    )
    inv_rows = (
        sd["inv_rows"]
        if "inv_rows" in sd
        else rows_to_dicts(
            conn.execute(
                """
                SELECT ib.* FROM inventory_balances ib
                JOIN products p ON p.id = ib.product_id
                WHERE p.archived = 0
                """
            ).fetchall()
        )
    )

    # Existencia física total por producto (para etiqueta Sin exhibir)
    total_phys_by_prod: Dict[int, float] = defaultdict(float)
    floor_phys_by_prod: Dict[int, float] = defaultdict(float)
    for inv in inv_rows:
        qty = float(inv["qty_physical"] or 0.0)
        total_phys_by_prod[inv["product_id"]] += qty
        if inv["location_id"] in floor_loc_to_store:
            floor_phys_by_prod[inv["product_id"]] += qty

    # Notificaciones de producto sin stock dentro de la ventana
    notice_window = int(params("stockout_notice_window_days"))
    notice_weight = float(params("stockout_notice_demand_weight"))
    notice_cutoff = (as_of - timedelta(days=notice_window)).isoformat()
    notices = rows_to_dicts(
        conn.execute(
            "SELECT * FROM stockout_notifications WHERE resolved = 0 AND created_at >= ?",
            (notice_cutoff,),
        ).fetchall()
    )
    notice_units_by_prod: Dict[int, float] = defaultdict(float)
    for n in notices:
        notice_units_by_prod[n["product_id"]] += float(n.get("qty_requested") or 1) * notice_weight

    # Fotos diarias (para meses sin existencia, días en piso, días en quiebre)
    snap_rows = (
        sd["snap_rows"]
        if "snap_rows" in sd
        else rows_to_dicts(
            conn.execute(
                """
                SELECT ds.snapshot_date, ds.product_id, ds.location_id,
                       ds.qty_physical, ds.qty_reserved, ds.discount_pct
                FROM daily_snapshots ds
                JOIN products p ON p.id = ds.product_id
                WHERE p.archived = 0
                ORDER BY ds.snapshot_date
                """
            ).fetchall()
        )
    )

    # Ventanas de fechas
    months_24 = _build_month_keys(as_of, 24)
    months_12 = months_24[-12:]
    months_6 = months_24[-6:]
    months_3 = months_24[-3:]
    months_prev3 = months_24[-6:-3]
    months_ly_3 = months_24[-15:-12] if len(months_24) >= 15 else []

    d_30_ago = (as_of - timedelta(days=30)).isoformat()
    d_60_ago = (as_of - timedelta(days=60)).isoformat()
    d_90_ago = (as_of - timedelta(days=90)).isoformat()
    d_180_ago = (as_of - timedelta(days=180)).isoformat()
    d_365_ago = (as_of - timedelta(days=365)).isoformat()

    # Procesar daily_snapshots
    # Disponibilidad por producto y día; días en piso por producto/tienda y ventana
    day_avail_by_prod: Dict[int, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
    floor_days_30: Dict[int, set] = defaultdict(set)
    floor_days_6m_store: Dict[int, Dict[int, int]] = defaultdict(lambda: defaultdict(int))
    floor_days_12m_store: Dict[int, Dict[int, int]] = defaultdict(lambda: defaultdict(int))
    floor_days_3m_store: Dict[int, Dict[int, int]] = defaultdict(lambda: defaultdict(int))
    floor_days_prev3m_store: Dict[int, Dict[int, int]] = defaultdict(lambda: defaultdict(int))
    floor_days_all: Dict[int, set] = defaultdict(set)
    floor_dates_by_prod_ym: Dict[int, Dict[str, int]] = defaultdict(lambda: defaultdict(int))
    snap_dates_by_prod_ym: Dict[int, Dict[str, set]] = defaultdict(lambda: defaultdict(set))
    discount_by_prod_ym: Dict[int, Dict[str, List[float]]] = defaultdict(lambda: defaultdict(list))

    for sr in snap_rows:
        sdate = sr["snapshot_date"]
        pid = sr["product_id"]
        lid = sr["location_id"]
        avail = max(0.0, float(sr["qty_physical"] or 0.0) - float(sr["qty_reserved"] or 0.0))
        ym = sdate[:7]
        snap_dates_by_prod_ym[pid][ym].add(sdate)
        if lid in sellable_loc_ids:
            day_avail_by_prod[pid][sdate] += avail
        discount_by_prod_ym[pid][ym].append(float(sr["discount_pct"] or 0.0))

        if lid in floor_loc_to_store and float(sr["qty_physical"] or 0.0) > 0:
            sid = floor_loc_to_store[lid]
            floor_days_all[pid].add(sdate)
            floor_dates_by_prod_ym[pid][ym] += 1
            if sdate >= d_30_ago:
                floor_days_30[pid].add(sdate)
            if sdate >= d_180_ago:
                floor_days_6m_store[pid][sid] += 1
            if sdate >= d_365_ago:
                floor_days_12m_store[pid][sid] += 1
            if sdate >= d_90_ago:
                floor_days_3m_store[pid][sid] += 1
            elif sdate >= d_180_ago:
                floor_days_prev3m_store[pid][sid] += 1

    # Meses completos sin stock por producto (si hay fotos en el mes y TODOS los días tienen avail <= 0)
    full_stockout_months: Dict[int, set] = defaultdict(set)
    stockout_days_6m: Dict[int, int] = defaultdict(int)
    for pid, ym_dates in snap_dates_by_prod_ym.items():
        for ym, dates_set in ym_dates.items():
            if len(dates_set) >= 15:
                if all(day_avail_by_prod[pid].get(d, 0.0) <= 0.0 for d in dates_set):
                    full_stockout_months[pid].add(ym)
        for sdate, avail in day_avail_by_prod[pid].items():
            if sdate >= d_180_ago and avail <= 0.0:
                stockout_days_6m[pid] += 1

    # Detección automática de picos no enlazados
    auto_detected_peaks = detect_unlinked_peaks(sales_rows, products_by_id, peaks_by_id, params)

    base_disc_max = float(params("base_discount_max_pct"))
    agg_disc_min = float(params("aggressive_discount_min_pct"))
    peak_month_mult = float(params("peak_month_multiplier"))

    # Acumuladores por producto
    # clean_all: incluye is_special_order (para Top, análisis comercial, presupuesto)
    # clean_demand: excluye is_special_order (para demanda de resurtido)
    # clean_base_demand: excluye is_special_order y excluye descuento agresivo (>=35%) y picos Promoción
    monthly_clean_all: Dict[int, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
    monthly_clean_demand: Dict[int, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
    monthly_clean_base_demand: Dict[int, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
    monthly_excluded: Dict[int, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
    monthly_discount_wsum: Dict[int, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
    monthly_discount_units: Dict[int, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
    monthly_peaks_label: Dict[int, Dict[str, str]] = defaultdict(dict)

    # Ventanas rodantes y desgloses
    units_6m_all: Dict[int, float] = defaultdict(float)
    units_6m_base: Dict[int, float] = defaultdict(float)
    units_6m_mid: Dict[int, float] = defaultdict(float)
    units_6m_agg: Dict[int, float] = defaultdict(float)
    units_6m_disc_valid: Dict[int, float] = defaultdict(float)
    units_12m_all: Dict[int, float] = defaultdict(float)
    units_12m_base: Dict[int, float] = defaultdict(float)
    units_12m_mid: Dict[int, float] = defaultdict(float)
    units_12m_agg: Dict[int, float] = defaultdict(float)
    units_12m_disc_valid: Dict[int, float] = defaultdict(float)
    units_30d_demand: Dict[int, float] = defaultdict(float)
    units_90d_demand: Dict[int, float] = defaultdict(float)
    units_3m_store: Dict[int, Dict[int, float]] = defaultdict(lambda: defaultdict(float))
    units_prev3m_store: Dict[int, Dict[int, float]] = defaultdict(lambda: defaultdict(float))
    units_6m_store: Dict[int, Dict[int, float]] = defaultdict(lambda: defaultdict(float))
    units_12m_store: Dict[int, Dict[int, float]] = defaultdict(lambda: defaultdict(float))

    rev_6m: Dict[int, float] = defaultdict(float)
    cost_6m: Dict[int, float] = defaultdict(float)
    rev_12m: Dict[int, float] = defaultdict(float)
    rev_margin_12m: Dict[int, float] = defaultdict(float)
    cost_12m: Dict[int, float] = defaultdict(float)
    disc_wsum_6m: Dict[int, float] = defaultdict(float)
    disc_units_6m: Dict[int, float] = defaultdict(float)
    disc_wsum_12m: Dict[int, float] = defaultdict(float)
    disc_units_12m: Dict[int, float] = defaultdict(float)
    has_est_disc: Dict[int, bool] = defaultdict(bool)
    first_sale_date: Dict[int, str] = {}
    last_sale_date_by_prod_store: Dict[int, Dict[int, str]] = defaultdict(dict)
    b2b_units_12m: Dict[int, float] = defaultdict(float)
    b2b_rev_12m: Dict[int, float] = defaultdict(float)
    below_cost_units_12m: Dict[int, float] = defaultdict(float)
    below_cost_lines_12m: Dict[int, int] = defaultdict(int)
    below_cost_loss_12m: Dict[int, float] = defaultdict(float)
    list_price_history_by_prod: Dict[int, Dict[str, float]] = defaultdict(dict)

    # Proveedores (para calcular margen real sobre costo puesto en CEDIS) y categoría única DOC 4
    suppliers = (
        sd["suppliers"]
        if "suppliers" in sd
        else {s["id"]: s for s in rows_to_dicts(conn.execute("SELECT * FROM suppliers").fetchall())}
    )
    creata_cat_by_prod: Dict[int, str] = {
        p["id"]: resolve_product_category(
            {
                **p,
                "supplier_type": (suppliers.get(p.get("supplier_id")) or {}).get("supplier_type"),
            }
        )
        for p in products
    }
    iva_rate = float(params("iva_rate"))

    # Para estacionalidad 24m (overall y por categoría)
    cat_month_rev: Dict[str, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
    all_month_rev: Dict[str, float] = defaultdict(float)
    # Para presupuesto: costo de venta limpio por categoría y mes (YYYY-MM)
    cat_month_cogs: Dict[str, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
    cat_store_month_cogs: Dict[str, Dict[int, Dict[str, float]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(float))
    )

    months_12_set = set(months_12)
    months_6_set = set(months_6)
    months_24_set = set(months_24)
    min_cost_perf = float(params("performance_min_cost_mxn"))

    def _accumulate_clean_product_sale(
        target_pid: int,
        target_cat: str,
        *,
        sdate: str,
        ym: str,
        sid: Optional[int],
        units: float,
        net_price: float,
        list_price_u: float,
        unit_cost: float,
        disc: float,
        is_special: bool,
        disc_valid: bool,
        margin_valid: bool,
        sold_below: bool,
        peak_class: Optional[str],
        discount_estimated: bool,
        include_cat_totals: bool,
    ) -> None:
        if target_pid not in first_sale_date or sdate < first_sale_date[target_pid]:
            first_sale_date[target_pid] = sdate
        if units > 0 and sid is not None and sid in stores_by_id:
            prev_ls = last_sale_date_by_prod_store[target_pid].get(sid)
            if not prev_ls or sdate > prev_ls:
                last_sale_date_by_prod_store[target_pid][sid] = sdate

        if discount_estimated:
            has_est_disc[target_pid] = True

        if list_price_u > 0 and units > 0 and disc_valid:
            list_price_history_by_prod[target_pid][ym] = round(list_price_u, 2)

        monthly_clean_all[target_pid][ym] += units
        if not is_special:
            monthly_clean_demand[target_pid][ym] += units
            if (not disc_valid or disc < agg_disc_min) and peak_class != "Promoción":
                monthly_clean_base_demand[target_pid][ym] += units

        if units > 0 and disc_valid:
            monthly_discount_wsum[target_pid][ym] += disc * units
            monthly_discount_units[target_pid][ym] += units

        if include_cat_totals:
            if ym in months_24_set:
                cat_month_rev[target_cat][ym] += units * net_price
                all_month_rev[ym] += units * net_price
            if margin_valid:
                cat_month_cogs[target_cat][ym] += units * unit_cost
                if sid is not None and sid in stores_by_id:
                    cat_store_month_cogs[target_cat][sid][ym] += units * unit_cost

        if ym in months_6_set:
            units_6m_all[target_pid] += units
            if disc_valid:
                units_6m_disc_valid[target_pid] += units
                if disc <= base_disc_max:
                    units_6m_base[target_pid] += units
                elif disc >= agg_disc_min:
                    units_6m_agg[target_pid] += units
                else:
                    units_6m_mid[target_pid] += units
                if units > 0:
                    disc_wsum_6m[target_pid] += disc * units
                    disc_units_6m[target_pid] += units
            rev_6m[target_pid] += units * net_price
            if margin_valid:
                cost_6m[target_pid] += units * unit_cost

        if ym in months_12_set:
            units_12m_all[target_pid] += units
            if disc_valid:
                units_12m_disc_valid[target_pid] += units
                if disc <= base_disc_max:
                    units_12m_base[target_pid] += units
                elif disc >= agg_disc_min:
                    units_12m_agg[target_pid] += units
                else:
                    units_12m_mid[target_pid] += units
                if units > 0:
                    disc_wsum_12m[target_pid] += disc * units
                    disc_units_12m[target_pid] += units
            rev_12m[target_pid] += units * net_price
            if margin_valid:
                rev_margin_12m[target_pid] += units * net_price
                cost_12m[target_pid] += units * unit_cost
            if sold_below and margin_valid and units > 0:
                below_cost_units_12m[target_pid] += units
                below_cost_lines_12m[target_pid] += 1
                below_cost_loss_12m[target_pid] += max(0.0, (unit_cost - net_price) * units)

        if not is_special:
            if sdate >= d_30_ago:
                units_30d_demand[target_pid] += units
            if sdate >= d_90_ago:
                units_90d_demand[target_pid] += units

        if sid is not None and sid in stores_by_id:
            if sdate >= d_180_ago:
                units_6m_store[target_pid][sid] += units
            if sdate >= d_365_ago:
                units_12m_store[target_pid][sid] += units
            if sdate >= d_90_ago:
                units_3m_store[target_pid][sid] += units
            elif sdate >= d_180_ago:
                units_prev3m_store[target_pid][sid] += units

    for row in sales_rows:
        pid = row["product_id"]
        if pid not in products_by_id:
            continue
        # Complemento 11 dic Sec. 3: excluir partidas Informativo de ventas limpias
        if (row.get("order_status") or "").strip().lower() == "informativo":
            continue
        prod = products_by_id[pid]
        cat = prod["category"]
        ccat = creata_cat_by_prod.get(pid, "NEW")
        sdate = row["sale_date"]
        ym = sdate[:7]
        sid = row.get("store_id")
        raw_units = float(row["units"] or 0.0)
        units = -abs(raw_units) if (row["is_return"] and raw_units > 0) else raw_units

        # En Paso 2 (`price_includes_iva=1`), Precio y Costo vienen con IVA: normalizar montos a sin IVA
        iva_div = (1.0 + iva_rate) if row.get("price_includes_iva") else 1.0
        net_price = float(row["net_price_unit"] or 0.0) / iva_div
        list_price_u = float(row.get("list_price_unit") or 0.0) / iva_div
        unit_cost = float(row["unit_cost"] or 0.0) / iva_div
        disc = float(row["discount_pct"] or 0.0)
        is_special = bool(row["is_special_order"])
        disc_valid = (row.get("discount_valid") is None) or bool(row.get("discount_valid"))
        margin_valid = ((row.get("margin_valid") is None) or bool(row.get("margin_valid"))) and unit_cost > min_cost_perf
        sold_below = bool(row.get("sold_below_cost"))

        # DOC 4 Sec. 5.7: excluir PROJECT, SERV, TALLER y ARCHIVADO de estadística limpia de tiendas
        if row["channel"] == "Proyecto" or ccat == "PROJECT":
            monthly_excluded[pid][ym] += max(0.0, units)
            if ym in months_12_set or sdate >= d_365_ago:
                b2b_units_12m[pid] += units
                b2b_rev_12m[pid] += units * net_price
            continue

        if ccat in STORE_STATS_EXCLUDED_CATEGORIES:
            monthly_excluded[pid][ym] += max(0.0, units)
            continue

        # Sucursales válidas fuera de las 4 tiendas físicas (ej. OUTLET COLOSIO, ADMINISTRACION, REZAGADOS)
        if row.get("source") == "paso2_ventas" and (sid is None or sid not in stores_by_id):
            monthly_excluded[pid][ym] += max(0.0, units)
            continue

        # Clasificación de pico
        peak_id = row.get("peak_id")
        peak_class = None
        if peak_id and peak_id in peaks_by_id:
            peak_class = peaks_by_id[peak_id]["classification"]
            monthly_peaks_label[pid][ym] = f"Pico ({peak_class})"
        elif row["id"] in auto_detected_peaks:
            peak_class = "Sin clasificar"
            monthly_peaks_label[pid][ym] = "Pico (Sin clasificar)"

        if peak_class in EXCLUDED_PEAK_CLASSIFICATIONS:
            monthly_excluded[pid][ym] += max(0.0, units)
            continue

        # DOC 4 Sec. 5.7: si es SPEC con base_product_id válido, sumar venta limpia al producto base (y su modelo)
        raw_base_pid = prod.get("base_product_id")
        base_pid: Optional[int] = None
        if ccat == "SPEC" and raw_base_pid is not None:
            cand_base = int(raw_base_pid)
            if (
                cand_base != pid
                and cand_base in products_by_id
                and creata_cat_by_prod.get(cand_base) not in STORE_STATS_EXCLUDED_CATEGORIES
                and creata_cat_by_prod.get(cand_base) != "SPEC"
            ):
                base_pid = cand_base

        _accumulate_clean_product_sale(
            pid,
            cat,
            sdate=sdate,
            ym=ym,
            sid=sid,
            units=units,
            net_price=net_price,
            list_price_u=list_price_u,
            unit_cost=unit_cost,
            disc=disc,
            is_special=is_special,
            disc_valid=disc_valid,
            margin_valid=margin_valid,
            sold_below=sold_below,
            peak_class=peak_class,
            discount_estimated=bool(row.get("discount_estimated")),
            include_cat_totals=(base_pid is None),
        )
        if base_pid is not None:
            _accumulate_clean_product_sale(
                base_pid,
                products_by_id[base_pid]["category"],
                sdate=sdate,
                ym=ym,
                sid=sid,
                units=units,
                net_price=net_price,
                list_price_u=list_price_u,
                unit_cost=unit_cost,
                disc=disc,
                is_special=False,
                disc_valid=disc_valid,
                margin_valid=margin_valid,
                sold_below=sold_below,
                peak_class=peak_class,
                discount_estimated=bool(row.get("discount_estimated")),
                include_cat_totals=True,
            )

    # Detección de mes atípico (> 2.5x promedio 6 meses) para marcarlo en chart_24m
    unclassified_peak_prods: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for pk in peaks:
        if pk["classification"] == "Sin clasificar" and pk.get("product_id"):
            unclassified_peak_prods[pk["product_id"]].append(pk)

    # 1. Estacionalidad 24 meses (global y por categoría)
    default_seasonality_raw = params("seasonality_default_indices") or {}
    default_seasonality = {int(k): float(v) for k, v in default_seasonality_raw.items()}

    def _compute_seasonality_from_rev(month_rev_map: Dict[str, float]) -> Dict[int, float]:
        by_cal_month: Dict[int, List[float]] = defaultdict(list)
        for ym, val in month_rev_map.items():
            if val > 0:
                m_num = int(ym.split("-")[1])
                by_cal_month[m_num].append(val)
        if len(by_cal_month) < 12:
            return dict(default_seasonality)
        avgs = {m: sum(vals) / len(vals) for m, vals in by_cal_month.items()}
        overall_avg = sum(avgs.values()) / len(avgs) if avgs else 0.0
        if overall_avg <= 0:
            return dict(default_seasonality)
        indices = {}
        for m in range(1, 13):
            raw_idx = avgs.get(m, overall_avg) / overall_avg
            # Limitar ruido extremo en categorías pequeñas mezclando solo si está sano
            indices[m] = round(raw_idx, 2)
        return indices

    global_seasonality = _compute_seasonality_from_rev(all_month_rev)
    category_seasonality: Dict[str, Dict[int, float]] = {}
    for cat in {p["category"] for p in products}:
        category_seasonality[cat] = _compute_seasonality_from_rev(cat_month_rev.get(cat, {}))

    # 2. Demanda base por producto (últimos 6 meses excluyendo meses completos sin stock + 50/30/20)
    w3 = float(params("sales_weight_3m"))
    w6 = float(params("sales_weight_6m"))
    w12 = float(params("sales_weight_12m"))
    w_sum = (w3 + w6 + w12) or 1.0

    sku_raw_monthly: Dict[int, Dict[str, Any]] = {}
    model_demand_sum: Dict[str, float] = defaultdict(float)
    model_6m_units_by_sku: Dict[str, Dict[int, float]] = defaultdict(dict)
    model_active_skus: Dict[str, List[int]] = defaultdict(list)

    for p in products:
        pid = p["id"]
        model = _model_group_key(p)
        oos_set = full_stockout_months.get(pid, set())

        sales_6m_list = []
        valid_6m_vals = []
        valid_6m_base_vals = []
        for ym in months_6:
            u_all = round(max(0.0, monthly_clean_all[pid].get(ym, 0.0)), 2)
            u_dem = max(0.0, monthly_clean_demand[pid].get(ym, 0.0))
            u_base = max(0.0, monthly_clean_base_demand[pid].get(ym, 0.0))
            is_oos = ym in oos_set and u_all <= 0.0
            sales_6m_list.append({
                "month": ym,
                "units": u_all,
                "units_demand": round(u_dem, 2),
                "out_of_stock_full_month": is_oos,
            })
            if not is_oos:
                valid_6m_vals.append(u_all)
                valid_6m_base_vals.append(u_base)

        avg_6m_all = (sum(valid_6m_vals) / len(valid_6m_vals)) if valid_6m_vals else 0.0
        avg_6m_base = (sum(valid_6m_base_vals) / len(valid_6m_base_vals)) if valid_6m_base_vals else 0.0

        # 3m recientes (base demand)
        valid_3m = [
            max(0.0, monthly_clean_base_demand[pid].get(ym, 0.0))
            for ym in months_3
            if not (ym in oos_set and monthly_clean_all[pid].get(ym, 0.0) <= 0.0)
        ]
        avg_3m_base = (sum(valid_3m) / len(valid_3m)) if valid_3m else avg_6m_base

        # Mismo periodo año anterior (3m hace 1 año)
        ly_vals = [
            max(0.0, monthly_clean_base_demand[pid].get(ym, 0.0))
            for ym in months_ly_3
            if monthly_clean_all[pid].get(ym, 0.0) > 0 or ym in monthly_clean_all[pid]
        ]
        if ly_vals:
            avg_ly_base = sum(ly_vals) / len(ly_vals)
            weighted_monthly = (w3 * avg_3m_base + w6 * avg_6m_base + w12 * avg_ly_base) / w_sum
        else:
            # Sin historia del año anterior: re-normalizar 50/30
            w_recent = (w3 + w6) or 1.0
            weighted_monthly = (w3 * avg_3m_base + w6 * avg_6m_base) / w_recent

        # Sumar notificaciones manuales de producto sin stock (PM Sec. 16 p. 23)
        notice_add = notice_units_by_prod.get(pid, 0.0)
        weighted_monthly_with_notices = weighted_monthly + notice_add

        # Verificar mes atípico > 2.5x promedio 6m
        if avg_6m_all > 0:
            for item in sales_6m_list:
                if item["units"] > avg_6m_all * peak_month_mult and item["month"] not in monthly_peaks_label[pid]:
                    monthly_peaks_label[pid][item["month"]] = "Pico (mes atípico)"

        sku_raw_monthly[pid] = {
            "sales_6m": sales_6m_list,
            "avg_6m_all": avg_6m_all,
            "avg_6m_base": avg_6m_base,
            "avg_3m_base": avg_3m_base,
            "weighted_monthly_raw": weighted_monthly_with_notices,
            "notice_units_added": notice_add,
        }

        ccat_p = creata_cat_by_prod.get(pid, "NEW")
        no_demand_share = (
            p["status"] in NO_DEMAND_SHARE_STATUSES
            or ccat_p in STORE_STATS_EXCLUDED_CATEGORIES
            or ccat_p in ("SPEC", "DESCON")
        )
        if ccat_p not in STORE_STATS_EXCLUDED_CATEGORIES and ccat_p != "SPEC":
            model_demand_sum[model] += weighted_monthly_with_notices
        if not no_demand_share:
            model_active_skus[model].append(pid)
            model_6m_units_by_sku[model][pid] = max(0.0, units_6m_all[pid])

    # Reparto de demanda del modelo a sus claves vigentes (PM Sec. 16 p. 21; SPEC nunca recibe demanda)
    distributed_monthly_demand: Dict[int, float] = {}
    sku_model_share: Dict[int, float] = {}
    for p in products:
        pid = p["id"]
        ccat_p = creata_cat_by_prod.get(pid, "NEW")
        model = _model_group_key(p)
        if (
            p["status"] in NO_DEMAND_SHARE_STATUSES
            or ccat_p in STORE_STATS_EXCLUDED_CATEGORIES
            or ccat_p in ("SPEC", "DESCON")
        ):
            distributed_monthly_demand[pid] = 0.0
            sku_model_share[pid] = 0.0
            continue
        active_list = model_active_skus[model]
        total_model_6m = sum(model_6m_units_by_sku[model].values())
        if total_model_6m > 0:
            share = model_6m_units_by_sku[model].get(pid, 0.0) / total_model_6m
        else:
            share = 1.0 / len(active_list) if active_list else 0.0
        sku_model_share[pid] = share
        distributed_monthly_demand[pid] = model_demand_sum[model] * share

    # 3. Piezas por mes exhibido (6m, 12m, 3m, prev3m) por producto y por tienda
    min_floor_days = int(params("min_floor_days_for_rate"))
    product_rates: Dict[int, Dict[str, Any]] = {}

    for p in products:
        pid = p["id"]
        f6_map = floor_days_6m_store.get(pid, {})
        f12_map = floor_days_12m_store.get(pid, {})
        f3_map = floor_days_3m_store.get(pid, {})
        fp3_map = floor_days_prev3m_store.get(pid, {})

        total_floor_days_6m = sum(f6_map.values())
        total_floor_days_12m = sum(f12_map.values())
        total_floor_days_3m = sum(f3_map.values())
        total_floor_days_prev3m = sum(fp3_map.values())

        # Si hay pocos días de foto diaria pero hay primera exhibición anterior, calculamos días reales en piso
        # usando las fotos diarias acumuladas (95 días en seed -> suficiente para >= 90 días!)
        u6_floor_total = sum(units_6m_store[pid].get(sid, 0.0) for sid in f6_map if f6_map[sid] > 0)
        u12_floor_total = sum(units_12m_store[pid].get(sid, 0.0) for sid in f12_map if f12_map[sid] > 0)
        u3_floor_total = sum(units_3m_store[pid].get(sid, 0.0) for sid in f3_map if f3_map[sid] > 0)
        up3_floor_total = sum(units_prev3m_store[pid].get(sid, 0.0) for sid in fp3_map if fp3_map[sid] > 0)

        rate_6m_numeric = (u6_floor_total / total_floor_days_6m * days_per_month) if total_floor_days_6m > 0 else 0.0
        rate_12m_numeric = (u12_floor_total / total_floor_days_12m * days_per_month) if total_floor_days_12m > 0 else 0.0

        # Ventana 3m vs 3m anteriores: usar denominadores comparables (solo fotos diarias en ambos si hay >=45 días en prev3m)
        if total_floor_days_prev3m >= 45 and total_floor_days_3m >= 45:
            rate_3m_numeric = u3_floor_total / total_floor_days_3m * days_per_month
            rate_prev3m_numeric = up3_floor_total / total_floor_days_prev3m * days_per_month
        else:
            prev3_u = sum(max(0.0, monthly_clean_all[pid].get(ym, 0.0)) for ym in months_prev3)
            cur3_u = sum(max(0.0, monthly_clean_all[pid].get(ym, 0.0)) for ym in months_3)
            active_stores_cnt = max(1, len([s for s, d in f6_map.items() if d > 0]))
            rate_prev3m_numeric = (prev3_u / 3.0) / active_stores_cnt
            rate_3m_numeric = (cur3_u / 3.0) / active_stores_cnt

        rate_6m_display: Any = round(rate_6m_numeric, 2) if total_floor_days_6m >= min_floor_days else "muestra insuficiente"
        rate_12m_display: Any = round(rate_12m_numeric, 2) if total_floor_days_12m >= min_floor_days else "muestra insuficiente"

        # Por tienda
        per_store_rates: Dict[int, Dict[str, Any]] = {}
        best_store_name = None
        best_store_rate = 0.0
        for sid, sinfo in stores_by_id.items():
            fd6 = f6_map.get(sid, 0)
            fd12 = f12_map.get(sid, 0)
            us6 = units_6m_store[pid].get(sid, 0.0)
            us12 = units_12m_store[pid].get(sid, 0.0)
            r6 = (us6 / fd6 * days_per_month) if fd6 > 0 else 0.0
            r12 = (us12 / fd12 * days_per_month) if fd12 > 0 else 0.0
            if r6 > best_store_rate:
                best_store_rate = r6
                best_store_name = sinfo["name"]
            per_store_rates[sid] = {
                "store_id": sid,
                "store_code": sinfo["code"],
                "store_name": sinfo["name"],
                "floor_days_6m": fd6,
                "floor_days_12m": fd12,
                "units_6m": round(us6, 1),
                "units_12m": round(us12, 1),
                "avg_monthly": round(us6 / 6.0, 2),
                "rate_6m_numeric": round(r6, 2),
                "rate_6m_display": round(r6, 2) if fd6 >= min_floor_days else "muestra insuficiente",
                "rate_12m_display": round(r12, 2) if fd12 >= min_floor_days else "muestra insuficiente",
                "last_sale_date": last_sale_date_by_prod_store[pid].get(sid),
            }

        product_rates[pid] = {
            "floor_days_total": len(floor_days_all.get(pid, set())),
            "floor_days_30d": len(floor_days_30.get(pid, set())),
            "floor_days_6m_sum": total_floor_days_6m,
            "floor_days_12m_sum": total_floor_days_12m,
            "rate_6m_numeric": round(rate_6m_numeric, 2),
            "rate_12m_numeric": round(rate_12m_numeric, 2),
            "rate_3m_numeric": round(rate_3m_numeric, 2),
            "rate_prev3m_numeric": round(rate_prev3m_numeric, 2),
            "rate_6m_display": rate_6m_display,
            "rate_12m_display": rate_12m_display,
            "per_store": per_store_rates,
            "best_store_name": best_store_name,
            "best_store_rate": round(best_store_rate, 2),
        }

    # 4. Etiqueta de rotación (PM Sec. 16 p. 23) — se calcula antes del Top para excluir "Rota con descuento"
    winner_pct = float(params("rotation_winner_percentile"))
    winner_base_pct = float(params("rotation_winner_base_share_pct"))
    disc_driven_pct = float(params("rotation_discount_driven_share_pct"))
    slow_pct = float(params("rotation_slow_percentile"))

    subcat_rate_pop: Dict[Optional[int], List[float]] = defaultdict(list)
    subcat_margin_pop: Dict[Optional[int], List[float]] = defaultdict(list)
    margin_gen_12m: Dict[int, float] = {}
    margin_gen_6m: Dict[int, float] = {}
    real_margin_pct_12m: Dict[int, float] = {}
    real_margin_landed_pct_12m: Dict[int, float] = {}
    base_share_by_prod: Dict[int, float] = {}
    agg_share_by_prod: Dict[int, float] = {}

    for p in products:
        pid = p["id"]
        sup = suppliers.get(p["supplier_id"], {"origin": "nacional", "name": ""})
        sup_origin = sup.get("origin") or "nacional"
        if sup.get("supplier_type") == "Servicio":
            fpct = 0.0
        elif sup.get("freight_pct") is not None:
            fpct = float(sup["freight_pct"])
        elif sup_origin == "importado":
            fpct = float(params("default_freight_pct_importado", category=p["category"], supplier=sup.get("name")))
        else:
            fpct = float(params("default_freight_pct_nacional", category=p["category"], supplier=sup.get("name")))

        rm12 = rev_margin_12m[pid]
        c12 = cost_12m[pid]
        m12 = rm12 - c12 if c12 > 0 else 0.0
        m6 = rev_6m[pid] - cost_6m[pid] if cost_6m[pid] > 0 else 0.0
        margin_gen_12m[pid] = round(m12, 2)
        margin_gen_6m[pid] = round(m6, 2)
        real_margin_pct_12m[pid] = round((m12 / rm12 * 100.0), 1) if rm12 > 0 and c12 > 0 else 0.0
        # Margen sobre costo puesto en CEDIS (Complemento p. 5: nacional suma % traída; importado ya la incluye)
        landed_c12 = c12 if sup_origin == "importado" else c12 * (1.0 + fpct / 100.0)
        real_margin_landed_pct_12m[pid] = round(((rm12 - landed_c12) / rm12 * 100.0), 1) if rm12 > 0 and c12 > 0 else 0.0

        u12_dv = max(0.0, units_12m_disc_valid[pid])
        if u12_dv > 0:
            base_share_by_prod[pid] = round(max(0.0, units_12m_base[pid]) / u12_dv * 100.0, 1)
            agg_share_by_prod[pid] = round(max(0.0, units_12m_agg[pid]) / u12_dv * 100.0, 1)
        else:
            base_share_by_prod[pid] = 0.0
            agg_share_by_prod[pid] = 0.0

        sc_id = p.get("top_subcategory_id")
        eff_rate = product_rates[pid]["rate_6m_numeric"] or sku_raw_monthly[pid]["avg_6m_all"]
        ccat_p = creata_cat_by_prod.get(pid, "NEW")
        if ccat_p not in STORE_STATS_EXCLUDED_CATEGORIES and ccat_p != "SPEC":
            subcat_rate_pop[sc_id].append(eff_rate)
            subcat_margin_pop[sc_id].append(m12)

    subcat_rate_sorted = {k: sorted(v) for k, v in subcat_rate_pop.items()}
    subcat_margin_sorted = {k: sorted(v) for k, v in subcat_margin_pop.items()}

    rotation_label_by_prod: Dict[int, str] = {}
    sales_pct_by_prod: Dict[int, float] = {}
    margin_pct_by_prod: Dict[int, float] = {}

    for p in products:
        pid = p["id"]
        sc_id = p.get("top_subcategory_id")
        eff_rate = product_rates[pid]["rate_6m_numeric"] or sku_raw_monthly[pid]["avg_6m_all"]
        s_pct = _percentile_rank_sorted(eff_rate, subcat_rate_sorted.get(sc_id, []))
        m_pct = _percentile_rank_sorted(margin_gen_12m[pid], subcat_margin_sorted.get(sc_id, []))
        sales_pct_by_prod[pid] = s_pct
        margin_pct_by_prod[pid] = m_pct

        has_inv = total_phys_by_prod.get(pid, 0.0) > 0
        no_floor_30 = product_rates[pid]["floor_days_30d"] == 0 and floor_phys_by_prod.get(pid, 0.0) <= 0
        if has_inv and no_floor_30:
            rot = "Sin exhibir"
        elif agg_share_by_prod[pid] >= disc_driven_pct and units_12m_all[pid] > 0:
            rot = "Rota con descuento"
        elif s_pct >= winner_pct and base_share_by_prod[pid] >= winner_base_pct and units_12m_all[pid] > 0:
            rot = "Ganador"
        elif s_pct < slow_pct:
            rot = "Lento"
        else:
            rot = "Normal"
        rotation_label_by_prod[pid] = rot

    # 5. Top por subcategoría (PM Sec. 9.2 y 16 p. 22)
    top_min_size = int(params("top_min_size"))
    top_max_size = int(params("top_max_size"))
    top_cum_pct = float(params("top_cumulative_units_pct"))
    top_min_monthly = float(params("top_min_monthly_units"))
    top_period_months = int(params("top_period_months"))

    # Agrupar por (top_subcategory_id, model_group_key) sin mezclar SKUs con model_name vacío ni categorías excluidas
    subcat_models: Dict[int, Dict[str, Dict[str, Any]]] = defaultdict(dict)
    for p in products:
        pid = p["id"]
        ccat_p = creata_cat_by_prod.get(pid, "NEW")
        if ccat_p in STORE_STATS_EXCLUDED_CATEGORIES or ccat_p == "SPEC":
            continue
        sc_id = p.get("top_subcategory_id")
        if sc_id is None:
            continue
        model = _model_group_key(p)
        entry = subcat_models[sc_id].setdefault(
            model,
            {
                "model_name": model,
                "units_12m": 0.0,
                "units_12m_disc_valid": 0.0,
                "units_12m_agg": 0.0,
                "rev_12m": 0.0,
                "cost_12m": 0.0,
                "product_ids": [],
                "rates_6m": [],
                "rates_3m": [],
                "rates_prev3m": [],
                "manual_override": None,
            },
        )
        entry["units_12m"] += max(0.0, units_12m_all[pid])
        entry["units_12m_disc_valid"] += max(0.0, units_12m_disc_valid[pid])
        entry["units_12m_agg"] += max(0.0, units_12m_agg[pid])
        entry["rev_12m"] += rev_12m[pid]
        entry["cost_12m"] += cost_12m[pid]
        entry["product_ids"].append(pid)
        if product_rates[pid]["rate_6m_numeric"] > 0:
            entry["rates_6m"].append(product_rates[pid]["rate_6m_numeric"])
        entry["rates_3m"].append(product_rates[pid]["rate_3m_numeric"])
        entry["rates_prev3m"].append(product_rates[pid]["rate_prev3m_numeric"])
        if ccat_p == "TOP" or p.get("is_top_manual") == 1:
            entry["manual_override"] = 1
        elif p.get("is_top_manual") is not None and entry["manual_override"] != 1:
            entry["manual_override"] = int(p["is_top_manual"])

    auto_top_models_by_subcat: Dict[int, set] = defaultdict(set)
    final_top_models_by_subcat: Dict[int, set] = defaultdict(set)
    subcat_summary: Dict[int, Dict[str, Any]] = {}

    for sc_id, sc_info in subcats_by_id.items():
        models_dict = subcat_models.get(sc_id, {})
        total_sc_units = sum(m["units_12m"] for m in models_dict.values())

        # Filtrar candidatos elegibles: >= 1 ud/mes y NO "Rota con descuento"
        eligible = []
        for m in models_dict.values():
            monthly_u = m["units_12m"] / max(1, top_period_months)
            disc_denom = m["units_12m_disc_valid"]
            agg_share = (m["units_12m_agg"] / disc_denom * 100.0) if disc_denom > 0 else 0.0
            is_disc_driven = agg_share >= disc_driven_pct and disc_denom > 0
            if monthly_u >= top_min_monthly and not is_disc_driven:
                eligible.append(m)

        eligible.sort(key=lambda x: x["units_12m"], reverse=True)

        # Propuesta automática: modelos que acumulan 60% de las unidades, acotado [2, 8]
        cum = 0.0
        auto_count = 0
        for m in eligible:
            auto_count += 1
            cum += m["units_12m"]
            if total_sc_units > 0 and (cum / total_sc_units * 100.0) >= top_cum_pct:
                break
        auto_proposed_size = max(top_min_size, min(top_max_size, auto_count)) if eligible else top_min_size
        configured_size = max(top_min_size, min(top_max_size, int(sc_info.get("top_size") or auto_proposed_size)))

        for m in eligible[:configured_size]:
            auto_top_models_by_subcat[sc_id].add(m["model_name"])
            final_top_models_by_subcat[sc_id].add(m["model_name"])

        # Aplicar fijación manual (is_top_manual = 1 fuerza Top, 0 quita Top)
        for m in models_dict.values():
            if m["manual_override"] == 1:
                final_top_models_by_subcat[sc_id].add(m["model_name"])
            elif m["manual_override"] == 0:
                final_top_models_by_subcat[sc_id].discard(m["model_name"])

        # Medianas de subcategoría para Etiqueta de desempeño (PM Sec. 16 p. 27)
        valid_model_sales = [m["units_12m"] for m in models_dict.values() if m["units_12m"] > 0]
        valid_model_margins = [
            ((m["rev_12m"] - m["cost_12m"]) / m["rev_12m"] * 100.0)
            for m in models_dict.values()
            if m["rev_12m"] > 0 and m["cost_12m"] > 0
        ]
        median_sales = (
            float(sc_info["median_sales_12m"])
            if sc_info.get("median_sales_12m") is not None
            else (statistics.median(valid_model_sales) if valid_model_sales else 0.0)
        )
        median_margin = (
            float(sc_info["median_margin_12m"])
            if sc_info.get("median_margin_12m") is not None
            else (statistics.median(valid_model_margins) if valid_model_margins else 40.0)
        )

        # Promedio de piezas por mes exhibido de los Top (para evaluación de Prueba)
        top_rates = []
        all_3m = []
        all_prev3m = []
        for m in models_dict.values():
            all_3m.extend(m["rates_3m"])
            all_prev3m.extend(m["rates_prev3m"])
            if m["model_name"] in final_top_models_by_subcat[sc_id]:
                if m["rates_6m"]:
                    top_rates.append(sum(m["rates_6m"]) / len(m["rates_6m"]))
                else:
                    top_rates.append(m["units_12m"] / max(1, top_period_months))
        top_avg_rate = (sum(top_rates) / len(top_rates)) if top_rates else (median_sales / 12.0 if median_sales else 1.0)

        # Mediana de demanda mensual (para productos nuevos sin sustituto)
        subcat_monthly_demands = [
            sku_raw_monthly[pid]["weighted_monthly_raw"]
            for m in models_dict.values()
            for pid in m["product_ids"]
            if sku_raw_monthly[pid]["weighted_monthly_raw"] > 0
        ]
        median_monthly_demand = statistics.median(subcat_monthly_demands) if subcat_monthly_demands else 1.0

        subcat_summary[sc_id] = {
            "id": sc_id,
            "name": sc_info["name"],
            "category": sc_info["category"],
            "top_size": configured_size,
            "auto_proposed_size": auto_proposed_size,
            "top_models": sorted(final_top_models_by_subcat[sc_id]),
            "auto_top_models": sorted(auto_top_models_by_subcat[sc_id]),
            "median_sales_12m": round(median_sales, 2),
            "median_margin_12m": round(median_margin, 2),
            "top_avg_pieces_per_month_exhibited": round(top_avg_rate, 2),
            "median_monthly_demand": round(median_monthly_demand, 2),
            "pieces_per_month_exhibited_3m": round(sum(all_3m) / len(all_3m), 2) if all_3m else 0.0,
            "pieces_per_month_exhibited_prev3m": round(sum(all_prev3m) / len(all_prev3m), 2) if all_prev3m else 0.0,
        }

    # 6. Etiqueta de desempeño (PM Sec. 16 p. 27-28) y armado del resultado por producto
    min_months_promesa = int(params("performance_min_months_promesa"))
    sell_through_windows = params("sell_through_windows_days") or [30, 60, 90]

    # Pre-cargar recepciones de OC recibidas para sell-through 30/60/90d
    rec_po_lines = rows_to_dicts(
        conn.execute(
            """
            SELECT pol.product_id, pol.qty_received, po.received_date
            FROM purchase_order_lines pol
            JOIN purchase_orders po ON po.id = pol.po_id
            WHERE po.received_date IS NOT NULL AND pol.qty_received > 0
            ORDER BY po.received_date DESC
            """
        ).fetchall()
    )
    latest_receipt_by_prod: Dict[int, Dict[str, Any]] = {}
    for rl in rec_po_lines:
        if rl["product_id"] not in latest_receipt_by_prod:
            latest_receipt_by_prod[rl["product_id"]] = rl

    # Ventas por producto y fecha para sell-through
    sales_by_prod_dates: Dict[int, List[Tuple[str, float]]] = defaultdict(list)
    for row in sales_rows:
        if row["channel"] == "Tienda" and not row["is_return"]:
            sales_by_prod_dates[row["product_id"]].append((row["sale_date"], float(row["units"] or 0.0)))

    sales_by_product: Dict[int, Dict[str, Any]] = {}
    for p in products:
        pid = p["id"]
        ccat_p = creata_cat_by_prod.get(pid, "NEW")
        sc_id = p.get("top_subcategory_id")
        sc_meta = subcat_summary.get(sc_id, {})
        model = _model_group_key(p)
        cost = float(p.get("cost") or 0.0)
        is_trial = bool(ccat_p == "NEW" or p["status"] == "Prueba")

        # Top (unificado con creata_category == 'TOP' y manual override)
        is_top_auto = model in auto_top_models_by_subcat.get(sc_id, set())
        is_vigente_for_top = (
            p["status"] not in NO_DEMAND_SHARE_STATUSES
            and ccat_p not in STORE_STATS_EXCLUDED_CATEGORIES
            and ccat_p not in ("SPEC", "DESCON")
            and (
                p["status"] != "Sin definir"
                or units_12m_all[pid] > 0
                or total_phys_by_prod.get(pid, 0.0) > 0
            )
        )
        if ccat_p == "TOP":
            is_top = True
        elif p.get("is_top_manual") is not None:
            is_top = bool(int(p["is_top_manual"]))
        else:
            is_top = model in final_top_models_by_subcat.get(sc_id, set()) and is_vigente_for_top
        top_differs_from_auto = is_top != is_top_auto

        # Meses con historia
        first_dt = parse_date(p.get("first_exhibition_date")) or parse_date(first_sale_date.get(pid))
        history_months = ((as_of - first_dt).days / days_per_month) if first_dt else 0.0

        # Etiqueta de desempeño (calculada por modelo cuando hay variantes)
        model_info = subcat_models.get(sc_id, {}).get(model) if sc_id else None
        model_units_12m = model_info["units_12m"] if model_info else units_12m_all[pid]
        if model_info and model_info["rev_12m"] > 0 and model_info["cost_12m"] > 0:
            model_margin_12m = (model_info["rev_12m"] - model_info["cost_12m"]) / model_info["rev_12m"] * 100.0
        else:
            model_margin_12m = real_margin_pct_12m[pid]

        has_valid_margin_data = cost > min_cost_perf or cost_12m[pid] > 0
        if not has_valid_margin_data or (units_12m_all[pid] > 0 and cost_12m[pid] <= 0 and cost <= min_cost_perf):
            perf_label = "Sin clasificar"
        elif units_12m_all[pid] > 0 and cost_12m[pid] <= 0:
            # Todas sus ventas 12m tuvieron Costo <= $1 (margin_valid = 0, Complemento p. 5)
            perf_label = "Sin clasificar"
        elif is_trial or history_months < min_months_promesa:
            perf_label = "Promesa"
        else:
            med_s = sc_meta.get("median_sales_12m", 0.0)
            med_m = sc_meta.get("median_margin_12m", 40.0)
            high_sales = model_units_12m >= med_s and model_units_12m > 0
            high_margin = model_margin_12m >= med_m
            if high_sales and high_margin:
                perf_label = "Estrella"
            elif high_sales and not high_margin:
                perf_label = "Vaca"
            elif not high_sales and high_margin:
                perf_label = "Joya"
            else:
                perf_label = "Lastre"

        prev_perf = p.get("previous_performance_label")
        perf_changed = bool(prev_perf and prev_perf != perf_label)
        is_top_vaca = is_top and perf_label == "Vaca"

        # Gráfica 24 meses (solo si se solicita detalle completo; en tabla se hidrata bajo demanda)
        chart_24m = []
        if include_chart_24m:
            oos_set = full_stockout_months.get(pid, set())
            for ym in months_24:
                u_c = round(max(0.0, monthly_clean_all[pid].get(ym, 0.0)), 2)
                u_e = round(max(0.0, monthly_excluded[pid].get(ym, 0.0)), 2)
                if monthly_discount_units[pid].get(ym, 0.0) > 0:
                    d_avg = round(monthly_discount_wsum[pid][ym] / monthly_discount_units[pid][ym], 1)
                elif discount_by_prod_ym[pid].get(ym):
                    d_avg = round(sum(discount_by_prod_ym[pid][ym]) / len(discount_by_prod_ym[pid][ym]), 1)
                else:
                    d_avg = float(p.get("current_discount_pct") or 20.0)
                has_snap_ym = len(snap_dates_by_prod_ym[pid].get(ym, set())) >= 15
                no_exh = has_snap_ym and floor_dates_by_prod_ym[pid].get(ym, 0) == 0
                pk_lbl = monthly_peaks_label[pid].get(ym)
                chart_24m.append({
                    "month": ym,
                    "units_clean": u_c,
                    "units_excluded": u_e,
                    "discount_pct": d_avg,
                    "no_stock": ym in oos_set,
                    "no_exhibition": no_exh,
                    "has_peak": pk_lbl is not None,
                    "peak_label": pk_lbl,
                })

        # Sell-through 30/60/90d (expone claves '30d'/'60d'/'90d' y alias 'd30_pct'/'d60_pct'/'d90_pct')
        sell_through = {}
        rec = latest_receipt_by_prod.get(pid)
        if rec and rec.get("received_date"):
            rec_dt = parse_date(rec["received_date"])
            rec_qty = float(rec["qty_received"] or 0.0)
            for w_days in sell_through_windows:
                wd = int(w_days)
                if rec_dt and rec_qty > 0:
                    end_dt = (rec_dt + timedelta(days=wd)).isoformat()
                    sold_w = sum(
                        u for sd_dt, u in sales_by_prod_dates.get(pid, [])
                        if rec["received_date"] <= sd_dt <= end_dt
                    )
                    val_st = round(min(100.0, sold_w / rec_qty * 100.0), 1)
                else:
                    val_st = None
                sell_through[f"{wd}d"] = val_st
                sell_through[f"d{wd}_pct"] = val_st
        else:
            for w_days in sell_through_windows:
                wd = int(w_days)
                sell_through[f"{wd}d"] = None
                sell_through[f"d{wd}_pct"] = None

        avg_disc_6m = (disc_wsum_6m[pid] / disc_units_6m[pid]) if disc_units_6m[pid] > 0 else float(p.get("current_discount_pct") or 20.0)
        avg_disc_12m = (disc_wsum_12m[pid] / disc_units_12m[pid]) if disc_units_12m[pid] > 0 else avg_disc_6m
        avg_net_price_6m = (rev_6m[pid] / units_6m_all[pid]) if units_6m_all[pid] > 0 else float(p["list_price"]) * (1.0 - avg_disc_6m / 100.0)

        w_monthly = distributed_monthly_demand[pid]
        internal_daily = w_monthly / days_per_month if days_per_month > 0 else 0.0

        # Venta perdida estimada en 6m (PM Sec. 16 p. 23)
        is_stocked_status = (
            p["status"] not in ("Bajo pedido", "Baja", "Candidato", "Sin definir")
            and ccat_p not in STORE_STATS_EXCLUDED_CATEGORIES
            and ccat_p != "SPEC"
        )
        sd_6m = (
            stockout_days_6m.get(pid, 0)
            if (is_stocked_status or units_6m_all[pid] > 0 or units_12m_all[pid] > 0)
            else 0
        )
        has_own_or_hist_demand = (
            units_6m_all[pid] > 0
            or units_12m_all[pid] > 0
            or sku_raw_monthly[pid]["weighted_monthly_raw"] > 0
        )
        effective_daily_for_loss = internal_daily if has_own_or_hist_demand else 0.0
        lost_u = sd_6m * effective_daily_for_loss + notice_units_by_prod.get(pid, 0.0)
        lost_mxn = lost_u * avg_net_price_6m

        # Resumen de historial de precio de lista (Complemento Sec. 3 pág. 4)
        lp_hist_map = list_price_history_by_prod.get(pid, {})
        lp_ordered = [lp_hist_map[k] for k in sorted(lp_hist_map.keys())]
        if lp_ordered:
            lp_min, lp_max = min(lp_ordered), max(lp_ordered)
            lp_first, lp_latest = lp_ordered[0], lp_ordered[-1]
            lp_changed = abs(lp_max - lp_min) > 1.0
            lp_change_pct = round(((lp_latest - lp_first) / lp_first) * 100.0, 1) if lp_first > 0 else 0.0
            historical_list_prices = {
                "min_price": lp_min,
                "max_price": lp_max,
                "first_price": lp_first,
                "latest_price": lp_latest,
                "changed": lp_changed,
                "change_pct": lp_change_pct,
                "points_count": len(lp_ordered),
                "series": [{"month": m, "list_price": lp_hist_map[m]} for m in sorted(lp_hist_map.keys())[-12:]],
            }
        else:
            historical_list_prices = {
                "min_price": None,
                "max_price": None,
                "first_price": None,
                "latest_price": None,
                "changed": False,
                "change_pct": 0.0,
                "points_count": 0,
                "series": [],
            }

        sales_by_product[pid] = {
            "product_id": pid,
            "creata_category": ccat_p,
            "is_trial": is_trial,
            "sales_6m": sku_raw_monthly[pid]["sales_6m"],
            "avg_monthly_sales": round(sku_raw_monthly[pid]["avg_6m_all"], 2),
            "avg_monthly_base": round(sku_raw_monthly[pid]["avg_6m_base"], 2),
            "weighted_monthly_demand": round(w_monthly, 2),
            "_internal_daily_demand": internal_daily,
            "model_demand_share": round(sku_model_share[pid], 4),
            "units_6m_clean": round(max(0.0, units_6m_all[pid]), 2),
            "units_6m_base_discount": round(max(0.0, units_6m_base[pid]), 2),
            "units_6m_mid_discount": round(max(0.0, units_6m_mid[pid]), 2),
            "units_6m_aggressive_discount": round(max(0.0, units_6m_agg[pid]), 2),
            "units_12m_clean": round(max(0.0, units_12m_all[pid]), 2),
            "units_12m_base_discount": round(max(0.0, units_12m_base[pid]), 2),
            "units_12m_mid_discount": round(max(0.0, units_12m_mid[pid]), 2),
            "units_12m_aggressive_discount": round(max(0.0, units_12m_agg[pid]), 2),
            "units_30d_demand": round(max(0.0, units_30d_demand[pid]), 2),
            "units_90d_demand": round(max(0.0, units_90d_demand[pid]), 2),
            "b2b_units_12m": round(b2b_units_12m[pid], 1),
            "b2b_rev_12m": round(b2b_rev_12m[pid], 2),
            "avg_discount_6m": round(avg_disc_6m, 1),
            "avg_discount_12m": round(avg_disc_12m, 1),
            "avg_net_price_6m": round(avg_net_price_6m, 2),
            "revenue_6m": round(rev_6m[pid], 2),
            "revenue_12m": round(rev_12m[pid], 2),
            "margin_generated_6m": margin_gen_6m[pid],
            "margin_generated_12m": margin_gen_12m[pid],
            "real_margin_pct_12m": real_margin_pct_12m[pid],
            "real_margin_landed_pct_12m": real_margin_landed_pct_12m[pid],
            "below_cost_units_12m": round(below_cost_units_12m[pid], 2),
            "below_cost_lines_12m": below_cost_lines_12m[pid],
            "below_cost_loss_mxn_12m": round(below_cost_loss_12m[pid], 2),
            "historical_list_prices": historical_list_prices,
            "list_price_changed": historical_list_prices["changed"],
            "base_discount_share_pct": base_share_by_prod[pid],
            "aggressive_discount_share_pct": agg_share_by_prod[pid],
            "has_estimated_discount": has_est_disc[pid],
            "rotation_label": rotation_label_by_prod[pid],
            "performance_label": perf_label,
            "performance_label_changed": perf_changed,
            "is_top_vaca": is_top_vaca,
            "is_top": is_top,
            "is_top_auto": is_top_auto,
            "top_differs_from_auto": top_differs_from_auto,
            "sales_percentile": sales_pct_by_prod[pid],
            "margin_percentile": margin_pct_by_prod[pid],
            "pieces_per_month_exhibited_6m": product_rates[pid]["rate_6m_display"],
            "pieces_per_month_exhibited_12m": product_rates[pid]["rate_12m_display"],
            "pieces_per_month_exhibited_6m_numeric": product_rates[pid]["rate_6m_numeric"],
            "pieces_per_month_exhibited_12m_numeric": product_rates[pid]["rate_12m_numeric"],
            "pieces_per_month_exhibited_3m": product_rates[pid]["rate_3m_numeric"],
            "pieces_per_month_exhibited_prev3m": product_rates[pid]["rate_prev3m_numeric"],
            "floor_days_total": product_rates[pid]["floor_days_total"],
            "floor_days_30d": product_rates[pid]["floor_days_30d"],
            "floor_days_6m_sum": product_rates[pid]["floor_days_6m_sum"],
            "per_store_sales": product_rates[pid]["per_store"],
            "best_store_name": product_rates[pid]["best_store_name"],
            "best_store_monthly_rate": product_rates[pid]["best_store_rate"],
            "stockout_days_6m": sd_6m,
            "lost_sales_units_6m": round(lost_u, 1),
            "lost_sales_mxn_6m": round(lost_mxn, 2),
            "stockout_notices_units": round(notice_units_by_prod.get(pid, 0.0), 1),
            "unclassified_peaks_count": len(unclassified_peak_prods.get(pid, [])),
            "chart_24m": chart_24m,
            "sell_through": sell_through,
            "history_months": round(history_months, 1),
        }

    return {
        "as_of": as_of.isoformat(),
        "months_24": months_24,
        "months_12": months_12,
        "months_6": months_6,
        "global_seasonality": global_seasonality,
        "category_seasonality": category_seasonality,
        "category_month_cogs": {k: dict(v) for k, v in cat_month_cogs.items()},
        "category_store_month_cogs": {
            cat: {sid: dict(m) for sid, m in smap.items()}
            for cat, smap in cat_store_month_cogs.items()
        },
        "subcategories": subcat_summary,
        "by_product": sales_by_product,
    }
