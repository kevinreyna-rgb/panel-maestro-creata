"""Orquestador del pipeline completo de motores, caché compacta, detalle bajo demanda
y recálculo incremental / en segundo plano (PM Sec. 13, 20).

Exporta:
- `recompute_all(conn, write_cache=True, param_overrides=None, narrative_adapter=None, auto_sync_photos=False, include_heavy_detail=True)`
- `load_cached_panel(conn)` — lectura compacta (<2 ms en RAM) sin detalle pesado de ficha
- `load_cached_budgets(conn)` — presupuestos por categoría (<1 ms en RAM)
- `load_cached_panel_row(conn, product_id)` — 1 fila por PK (<2 ms)
- `get_product_detail(conn, product_id)` — ficha completa con `chart_24m`, `how_calculated`, `inventory_by_location`, `open_orders`, `per_store_sales` y `commercial_analysis.signals` (<10 ms)
- `strip_row_for_table(row)` — elimina campos pesados de ficha para payload ligero de tabla
- `recompute_products_incremental(conn, product_ids, *, schedule_full_bg=True)` — recálculo instantáneo tras ediciones (<30 ms)
- `schedule_background_recompute(db_path, delay_seconds=1.5)` — refresco completo asíncrono con debounce
- `get_pipeline_bundle(conn, *, allow_write=False)` y `warm_caches(conn)` — precalentamiento thread-safe sin escrituras en GET
- `preview_parameter_change(conn, key, new_value, scope_type='global', scope_value='*')`
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple

from db import get_connection, now_iso, parse_param_value, rows_to_dicts
from engines import (
    CREATA_CATEGORY_LABELS,
    PANEL_EXCLUDED_CATEGORIES,
    _is_field_certified,
    compute_margin_pct,
    compute_product_costs,
    get_as_of_date,
    json_list,
    load_param_resolver,
    parse_date,
)
from engines.analytics_engine import compute_analytics_reports
from engines.budget_engine import (
    build_release_list,
    compute_category_budgets,
    compute_payment_calendar,
)
from engines.category_engine import resolve_product_category
from engines.discount_engine import compute_discount_engine
from engines.exhibition_engine import compute_exhibition_state, evaluate_semaphores_and_alerts
from engines.narrative_engine import (
    NarrativeAdapter,
    classify_commercial_label,
    compute_commercial_signals,
)
from engines.replenishment_engine import compute_replenishment_engine
from engines.sales_engine import build_single_product_chart_24m, compute_sales_engine


def filter_active_panel_rows(
    rows: Iterable[Dict[str, Any]],
    *,
    include_excluded: bool = False,
) -> List[Dict[str, Any]]:
    """Filtra la vista activa del panel excluyendo por defecto TALLER, SERV y ARCHIVADO (sin archivar en BD)."""
    if include_excluded:
        return list(rows)
    return [
        r
        for r in rows
        if resolve_product_category(r) not in PANEL_EXCLUDED_CATEGORIES
    ]

# Claves pesadas que SOLO necesita la ficha individual (/api/products/<id>), no la tabla del Panel Maestro
TABLE_DETAIL_ONLY_KEYS = frozenset({
    "chart_24m",
    "how_calculated",
    "per_store_sales",
    "photo_gallery",
    "exhibition_status_by_store_id",
    "inventory_by_location",
    "open_orders",
    "historical_list_prices",
    "floor_display_events",
    "eligible_display_stores",
})

# Cachés en memoria de proceso sincronizadas sin escanear `panel_cache` completo
_CACHE_LOCK = threading.Lock()
_PIPELINE_LOCKS: Dict[str, threading.Lock] = {}
_PANEL_MEM_CACHE: Dict[str, Tuple[Tuple[Any, ...], List[Dict[str, Any]]]] = {}
_BUDGET_MEM_CACHE: Dict[str, Tuple[Tuple[Any, ...], Dict[str, Dict[str, Any]]]] = {}
_BUNDLE_MEM_CACHE: Dict[str, Tuple[Tuple[Any, ...], Dict[str, Any]]] = {}
_LOCAL_CACHE_REV: Dict[str, int] = defaultdict(int)
_BG_TIMERS: Dict[str, threading.Timer] = {}


def _get_db_lock(db_key: str) -> threading.Lock:
    with _CACHE_LOCK:
        lk = _PIPELINE_LOCKS.get(db_key)
        if lk is None:
            lk = threading.Lock()
            _PIPELINE_LOCKS[db_key] = lk
        return lk


def _conn_db_key(conn: sqlite3.Connection) -> str:
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
        return str(row[2] or ":memory:") if row else ":memory:"
    except Exception:
        return ":memory:"


def _bump_local_rev(db_key: str) -> int:
    with _CACHE_LOCK:
        _LOCAL_CACHE_REV[db_key] += 1
        return _LOCAL_CACHE_REV[db_key]


def _fast_cache_signature(conn: sqlite3.Connection) -> Tuple[Any, ...]:
    """Firma rápida sin escanear los MB de `panel_cache.metrics_json` en DriveFS.

    Usa:
    - `SELECT MAX(computed_at) FROM panel_cache` (detecta cualquier actualización incremental)
    - `SELECT COUNT(*), MAX(computed_at) FROM budget_cache` (~25 filas pequeñas)
    - `SELECT MAX(id) FROM sync_runs` (si existe, 1 lectura por PK)
    - Contador en memoria `_LOCAL_CACHE_REV[db_key]` para invalidar tras ediciones incrementales.
    """
    db_key = _conn_db_key(conn)
    pc_meta = conn.execute("SELECT MAX(computed_at) AS m FROM panel_cache").fetchone()
    max_ts = pc_meta["m"] if pc_meta is not None else None
    has_panel = 1 if max_ts is not None else 0

    b_meta = conn.execute("SELECT COUNT(*) AS c, MAX(computed_at) AS m FROM budget_cache").fetchone()
    b_cnt = int(b_meta["c"] or 0) if b_meta else 0
    b_max = b_meta["m"] if b_meta else None

    sync_id = 0
    try:
        sr = conn.execute("SELECT MAX(id) AS m FROM sync_runs").fetchone()
        sync_id = int(sr["m"] or 0) if sr else 0
    except sqlite3.OperationalError:
        sync_id = 0

    with _CACHE_LOCK:
        rev = _LOCAL_CACHE_REV.get(db_key, 0)
    return (db_key, has_panel, max_ts, b_cnt, b_max, sync_id, rev)


def strip_row_for_table(row: Dict[str, Any]) -> Dict[str, Any]:
    """Devuelve una versión ligera de `row` optimizada para la tabla del Panel Maestro.

    Elimina `chart_24m`, `how_calculated`, `per_store_sales`, `inventory_by_location`,
    `open_orders`, `photo_gallery`, `exhibition_status_by_store_id` y `commercial_analysis.signals`,
    y compacta `exhibition_status_by_store`, `sales_6m` e `indicators`.
    """
    slim: Dict[str, Any] = {}
    for k, v in row.items():
        if k in TABLE_DETAIL_ONLY_KEYS:
            continue
        if k == "commercial_analysis" and isinstance(v, dict):
            slim[k] = {
                ck: cv
                for ck, cv in v.items()
                if ck != "signals"
            }
        elif k == "exhibition_status_by_store" and isinstance(v, dict):
            slim[k] = {
                sk: {
                    "store_id": sv.get("store_id"),
                    "store_code": sv.get("store_code"),
                    "store_name": sv.get("store_name"),
                    "allowed": sv.get("allowed"),
                    "obligation": sv.get("obligation"),
                    "state": sv.get("state"),
                    "floor_qty": sv.get("floor_qty", 0),
                    "warehouse_qty": sv.get("warehouse_qty", 0),
                    "days_on_floor_no_sale": sv.get("days_on_floor_no_sale", 0),
                }
                for sk, sv in v.items()
                if isinstance(sv, dict)
            }
        elif k == "sales_6m" and isinstance(v, list):
            slim[k] = [
                {
                    "month": m.get("month"),
                    "units": m.get("units", 0),
                    "out_of_stock_full_month": bool(m.get("out_of_stock_full_month")),
                }
                for m in v
                if isinstance(m, dict)
            ]
        elif k == "indicators" and isinstance(v, dict):
            compact_ind = {}
            for ik, iv in v.items():
                if isinstance(iv, dict):
                    compact_ind[ik] = {
                        "color": iv.get("color"),
                        "label": iv.get("label"),
                        "icon": iv.get("icon"),
                        "action": iv.get("action"),
                    }
                    if iv.get("color") in ("rojo", "ámbar"):
                        compact_ind[ik]["detail"] = iv.get("detail")
                else:
                    compact_ind[ik] = iv
            slim[k] = compact_ind
        else:
            slim[k] = v
    return slim


def _compact_row_for_db(row: Dict[str, Any]) -> str:
    """Serializa la fila compacta para `panel_cache.metrics_json`."""
    return json.dumps(strip_row_for_table(row), ensure_ascii=False, separators=(",", ":"))


def _hydrate_cached_row(raw_json: str) -> Dict[str, Any]:
    """Deserializa una fila compacta de `panel_cache` sin duplicar `exhibition_status_by_store_id`."""
    return json.loads(raw_json)


def _get_photo_index_safe(auto_sync: bool = False):
    """Obtiene el índice de fotos solo lectura una sola vez por corrida."""
    try:
        from services.github_photos import get_photo_index

        idx = get_photo_index()
        if auto_sync:
            idx.ensure_fresh()
        return idx
    except Exception:
        return None


def _lookup_product_photos(photo_idx: Any, product: Dict[str, Any]) -> Dict[str, Any]:
    """Resuelve Prioridad 1 (GitHub MCP-REPOCITORIO) + Prioridad 2 (Cotizacipón RAM)."""
    if photo_idx is None:
        return {}
    try:
        return (
            photo_idx.get_photos_for_product(
                product["sku"],
                photo_key=product.get("photo_key"),
                supplier_sku=product.get("supplier_sku"),
                product_name=product.get("name") or "",
                supplier_name=product.get("supplier_name") or "",
                auto_sync=False,
            )
            or {}
        )
    except TypeError:
        try:
            return (
                photo_idx.get_photos_for_product(
                    product["sku"],
                    photo_key=product.get("photo_key"),
                    supplier_sku=product.get("supplier_sku"),
                    auto_sync=False,
                )
                or {}
            )
        except Exception:
            return {}
    except Exception:
        return {}


def _load_shared_data(conn: sqlite3.Connection) -> Dict[str, Any]:
    """Carga todas las tablas operativas UNA sola vez por ejecución del pipeline."""
    products = rows_to_dicts(conn.execute("SELECT * FROM products WHERE archived = 0 ORDER BY id").fetchall())
    products_by_id = {p["id"]: p for p in products}
    suppliers_list = rows_to_dicts(conn.execute("SELECT * FROM suppliers").fetchall())
    suppliers = {s["id"]: s for s in suppliers_list}
    stores = rows_to_dicts(conn.execute("SELECT * FROM stores WHERE active = 1 ORDER BY id").fetchall())
    locations = rows_to_dicts(conn.execute("SELECT * FROM locations WHERE active = 1").fetchall())
    subcats = rows_to_dicts(conn.execute("SELECT * FROM top_subcategories").fetchall())
    exceptions = rows_to_dicts(conn.execute("SELECT * FROM product_store_exceptions WHERE active = 1").fetchall())
    cap_rows = rows_to_dicts(conn.execute("SELECT * FROM store_capacities").fetchall())
    reservations = rows_to_dicts(
        conn.execute("SELECT * FROM exhibition_reservations WHERE status = 'apartado'").fetchall()
    )
    set_memberships = rows_to_dicts(conn.execute("SELECT * FROM product_set_memberships").fetchall())
    peaks = rows_to_dicts(conn.execute("SELECT * FROM sales_peaks ORDER BY created_at DESC").fetchall())

    inv_rows = rows_to_dicts(
        conn.execute(
            """
            SELECT ib.* FROM inventory_balances ib
            JOIN products p ON p.id = ib.product_id
            WHERE p.archived = 0
            """
        ).fetchall()
    )
    sales_rows = rows_to_dicts(
        conn.execute(
            """
            SELECT sh.* FROM sales_history sh
            JOIN products p ON p.id = sh.product_id
            WHERE p.archived = 0
            ORDER BY sh.sale_date
            """
        ).fetchall()
    )
    snap_rows = rows_to_dicts(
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
    open_po_lines = rows_to_dicts(
        conn.execute(
            """
            SELECT pol.*, po.po_number, po.supplier_id, po.order_date, po.original_promised_date,
                   po.current_promised_date, po.status AS po_status,
                   po.is_for_customer_order AS po_for_customer,
                   po.is_for_customer_order AS po_cust,
                   s.name AS supplier_name
            FROM purchase_order_lines pol
            JOIN purchase_orders po ON po.id = pol.po_id
            JOIN suppliers s ON s.id = po.supplier_id
            WHERE po.status IN ('draft', 'open', 'partial') AND pol.line_status IN ('open', 'partial')
            ORDER BY po.current_promised_date ASC
            """
        ).fetchall()
    )

    try:
        floor_display_events = rows_to_dicts(
            conn.execute(
                """
                SELECT product_id, store_id, event_type, event_date, qty_after, notes, source
                FROM floor_display_events
                ORDER BY event_date DESC, id DESC
                """
            ).fetchall()
        )
    except sqlite3.OperationalError:
        floor_display_events = []

    return {
        "products": products,
        "products_by_id": products_by_id,
        "suppliers": suppliers,
        "stores": stores,
        "locations": locations,
        "subcats": subcats,
        "exceptions": exceptions,
        "cap_rows": cap_rows,
        "reservations": reservations,
        "set_memberships": set_memberships,
        "peaks": peaks,
        "inv_rows": inv_rows,
        "sales_rows": sales_rows,
        "snap_rows": snap_rows,
        "open_po_lines": open_po_lines,
        "floor_display_events": floor_display_events,
    }


def _detect_displacement(
    products: List[Dict[str, Any]],
    sales_by_prod: Dict[int, Dict[str, Any]],
    as_of: date,
) -> Dict[int, Dict[str, Any]]:
    """Detecta si un producto cayó coincidiendo con la entrada de un producto nuevo en la misma subcategoría."""
    new_by_subcat: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for p in products:
        sc_id = p.get("top_subcategory_id")
        if not sc_id:
            continue
        fdt = parse_date(p.get("first_exhibition_date"))
        if fdt and (as_of - fdt).days <= 120:
            new_by_subcat[sc_id].append(p)

    displaced: Dict[int, Dict[str, Any]] = {}
    for p in products:
        pid = p["id"]
        sc_id = p.get("top_subcategory_id")
        if not sc_id or not new_by_subcat.get(sc_id):
            continue
        rivals = [np for np in new_by_subcat[sc_id] if np["id"] != pid]
        if not rivals:
            continue
        s = sales_by_prod.get(pid, {})
        prev3 = float(s.get("pieces_per_month_exhibited_prev3m") or 0.0)
        cur3 = float(s.get("pieces_per_month_exhibited_3m") or 0.0)
        if prev3 > 0 and cur3 < prev3:
            drop_pct = ((prev3 - cur3) / prev3) * 100.0
            displaced[pid] = {
                "displaced_by_product": rivals[0]["name"],
                "displacement_drop_pct": round(drop_pct, 1),
            }
    return displaced


def _compute_certification_pct(
    products: List[Dict[str, Any]],
    suppliers: Dict[int, Dict[str, Any]],
) -> float:
    total_checks = 0
    certified_checks = 0
    for p in products:
        for field in ("cbm", "production_days", "min_order_qty"):
            total_checks += 1
            if _is_field_certified(p.get("certified_fields_json"), field):
                certified_checks += 1
    for s in suppliers.values():
        for field in ("freight_pct", "freight_days", "payment_terms"):
            total_checks += 1
            if _is_field_certified(s.get("certified_fields_json"), field):
                certified_checks += 1
    return round((certified_checks / total_checks) * 100.0, 1) if total_checks > 0 else 100.0


def recompute_all(
    conn: sqlite3.Connection,
    *,
    write_cache: bool = True,
    param_overrides: Optional[Dict[str, Any]] = None,
    narrative_adapter: Optional[NarrativeAdapter] = None,
    auto_sync_photos: bool = False,
    include_heavy_detail: bool = True,
    as_of: Optional[date] = None,
) -> Dict[str, Any]:
    """Ejecuta el pipeline completo de cálculo y actualiza `panel_cache` (compacto) y `budget_cache`."""
    as_of = as_of or get_as_of_date(conn)
    computed_at = now_iso()
    params = load_param_resolver(conn, overrides=param_overrides)
    adapter = narrative_adapter or NarrativeAdapter()

    # Carga única compartida por todos los motores (evita 6x lecturas redundantes sobre DriveFS)
    sd = _load_shared_data(conn)
    products = sd["products"]
    products_by_id = sd["products_by_id"]
    suppliers = sd["suppliers"]
    subcats_table = {s["id"]: s for s in sd["subcats"]}

    # 1. Venta limpia, estacionalidad, Top y etiquetas
    sales_result = compute_sales_engine(
        conn, params, as_of=as_of, shared_data=sd, include_chart_24m=include_heavy_detail
    )
    sales_by_prod = sales_result["by_product"]

    # 2. Exhibición, tiendas permitidas, pruebas, Sale/Entra, Nuevo vs viejo
    exh_state = compute_exhibition_state(conn, params, sales_result, as_of=as_of, shared_data=sd)

    # 3. Presupuesto base por categoría (pasos A–G)
    budget_result = compute_category_budgets(conn, params, sales_result, as_of=as_of, shared_data=sd)

    # 4. Resurtido (pasada 1) y Descuentos
    repl_pass1 = compute_replenishment_engine(
        conn,
        params,
        sales_result,
        exh_state,
        budget_result,
        as_of=as_of,
        shared_data=sd,
        include_how_calculated=include_heavy_detail,
    )
    disc_pass1 = compute_discount_engine(
        conn, params, sales_result, repl_pass1, exh_state, as_of=as_of, shared_data=sd
    )

    # 5. Análisis comercial (8 señales + etiqueta dominante) y retroalimentación a Resurtido (PM Sec. 9.8)
    displacement_map = _detect_displacement(products, sales_by_prod, as_of)
    commercial_by_prod: Dict[int, Dict[str, Any]] = {}
    commercial_labels: Dict[int, str] = {}

    for p in products:
        pid = p["id"]
        cat = p["category"]
        s_info = sales_by_prod[pid]
        d_info = disc_pass1["by_product"][pid]
        r_p1 = repl_pass1["by_product"][pid]
        st_map = exh_state["store_status_by_product"].get(pid, {})
        unexh_p = exh_state.get("unexhibited_by_product", {}).get(pid, {})
        allowed_names = [s["store_name"] for s in st_map.values() if s["allowed"]]
        exhibited_names = [s["store_name"] for s in st_map.values() if s["state"] == "En piso"]
        disp = displacement_map.get(pid, {})

        prod_metrics = {
            "days_on_floor_total": s_info["floor_days_total"],
            "pieces_per_month_exhibited_3m": s_info["pieces_per_month_exhibited_3m"],
            "pieces_per_month_exhibited_prev3m": s_info["pieces_per_month_exhibited_prev3m"],
            "pieces_per_month_exhibited_6m": s_info["pieces_per_month_exhibited_6m_numeric"],
            "pieces_per_month_non_exhibited_6m": 0.0,
            "sales_percentile": s_info["sales_percentile"],
            "margin_percentile": s_info["margin_percentile"],
            "price_effect_pct": d_info.get("price_effect_pct"),
            "price_change_before_monthly": d_info.get("price_change_before_monthly"),
            "price_change_after_monthly": d_info.get("price_change_after_monthly"),
            "price_sensitivity": d_info.get("price_sensitivity", "Sin datos"),
            "last_price_change_label": d_info.get("last_price_change_label"),
            "allowed_stores": allowed_names,
            "exhibited_stores": exhibited_names,
            "days_without_display": unexh_p.get("days_without_display"),
            "unexhibited_qty": unexh_p.get("unexhibited_qty", 0),
            "unexhibited_variant": unexh_p.get("unexhibited_variant"),
            "cedis_available": r_p1.get("cedis_available", 0),
            "best_store_name": s_info.get("best_store_name"),
            "best_store_monthly_rate": s_info.get("best_store_monthly_rate", 0.0),
            "stockout_days_6m": s_info.get("stockout_days_6m", 0),
            "lost_sales_units_6m": s_info.get("lost_sales_units_6m", 0.0),
            "lost_sales_mxn_6m": s_info.get("lost_sales_mxn_6m", 0.0),
            "aggressive_discount_share_pct": s_info.get("aggressive_discount_share_pct", 0.0),
            "base_discount_share_pct": s_info.get("base_discount_share_pct", 0.0),
            "displaced_by_product": disp.get("displaced_by_product"),
            "displacement_drop_pct": disp.get("displacement_drop_pct", 0.0),
            "has_estimated_discount": s_info.get("has_estimated_discount", False),
            "monthly_avg_clean": s_info.get("avg_monthly_sales", 0.0),
        }
        sc_meta = sales_result["subcategories"].get(p.get("top_subcategory_id"), {})
        signals = compute_commercial_signals(prod_metrics, sc_meta, params, category=cat)
        label, action, confidence = classify_commercial_label(signals, params, category=cat)
        comm_obj = adapter.format_commercial_analysis(signals, label, action, confidence, params, category=cat)
        comm_obj["signals"] = signals
        commercial_by_prod[pid] = comm_obj
        commercial_labels[pid] = label

    # 6. Pasada definitiva solo si hay etiquetas comerciales que ajustan demanda (PM Sec. 9.8)
    needs_feedback_pass = any(
        lbl in ("Limitado por existencia", "Depende del descuento")
        for lbl in commercial_labels.values()
    )
    if needs_feedback_pass:
        budget_result = compute_category_budgets(conn, params, sales_result, as_of=as_of, shared_data=sd)
        repl_result = compute_replenishment_engine(
            conn,
            params,
            sales_result,
            exh_state,
            budget_result,
            commercial_labels_by_prod=commercial_labels,
            as_of=as_of,
            shared_data=sd,
            include_how_calculated=include_heavy_detail,
        )
        disc_result = compute_discount_engine(
            conn, params, sales_result, repl_result, exh_state, as_of=as_of, shared_data=sd
        )
    else:
        repl_result = repl_pass1
        disc_result = disc_pass1

    # 7. Redacción determinista "por qué" + Semáforo (9 indicadores) + Alertas
    photo_idx = _get_photo_index_safe(auto_sync=auto_sync_photos)
    cached_photos_by_pid: Dict[int, Dict[str, Any]] = {}
    try:
        p_st = photo_idx.get_status() if photo_idx is not None and hasattr(photo_idx, "get_status") else {}
        photos_disabled = bool(p_st.get("disabled")) or (p_st.get("enabled") is False)
        if (
            not photos_disabled
            and int(p_st.get("drive_indexed_files", 0) or 0) == 0
            and int(p_st.get("local_indexed_files", 0) or 0) == 0
        ):
            for crow in conn.execute("SELECT product_id, metrics_json FROM panel_cache").fetchall():
                try:
                    cm = json.loads(crow["metrics_json"])
                    if cm.get("photo_product_url") or cm.get("photo_finish_url"):
                        cached_photos_by_pid[int(crow["product_id"])] = {
                            "product": cm.get("photo_product_url"),
                            "finish": cm.get("photo_finish_url"),
                            "gallery": cm.get("photo_gallery") or [],
                        }
                except Exception:
                    continue
    except Exception:
        cached_photos_by_pid = {}
    comments_counts = {
        r["product_id"]: int(r["c"])
        for r in conn.execute(
            "SELECT product_id, COUNT(*) AS c FROM comments_tasks WHERE product_id IS NOT NULL GROUP BY product_id"
        ).fetchall()
    }
    open_tasks_count = int(
        conn.execute("SELECT COUNT(*) FROM comments_tasks WHERE entry_type = 'tarea' AND status != 'cerrada'").fetchone()[0]
    )

    floor_events_by_prod: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for ev in sd.get("floor_display_events") or []:
        if len(floor_events_by_prod[ev["product_id"]]) < 50:
            floor_events_by_prod[ev["product_id"]].append(ev)

    store_occ_free_slots: Dict[Tuple[int, str], int] = {}
    for sid_o, occ_list in exh_state.get("store_occupation", {}).items():
        for oc in occ_list:
            store_occ_free_slots[(sid_o, oc["category"])] = int(oc.get("free_slots") or 0)

    panel_rows: List[Dict[str, Any]] = []
    panel_by_prod: Dict[int, Dict[str, Any]] = {}

    for p in products:
        pid = p["id"]
        cat = p["category"]
        sup = suppliers.get(p["supplier_id"], {"name": "", "origin": None})
        sc_info = subcats_table.get(p.get("top_subcategory_id"), {})
        s_info = sales_by_prod[pid]
        r_info = repl_result["by_product"][pid]
        d_info = disc_result["by_product"][pid]
        comm_info = commercial_by_prod[pid]
        st_status = exh_state["store_status_by_product"].get(pid, {})
        unexh_info = exh_state.get("unexhibited_by_product", {}).get(pid, {})

        why_repl = adapter.format_replenishment_why(
            {
                **r_info,
                "status": p["status"],
                "is_top": s_info["is_top"],
                "suggested_qty": r_info["suggested_order_qty"],
            },
            params,
            category=cat,
        )
        r_info["why_replenish"] = why_repl

        why_disc = adapter.format_discount_why(
            {
                **d_info,
                "status": p["status"],
                "current_discount": d_info["current_discount_pct"],
                "suggested_discount": d_info["suggested_discount_pct"],
                "coverage_months": r_info["coverage_months"],
                "days_on_floor_no_sale": exh_state["max_days_no_sale_by_product"].get(pid, 0),
                "sales_vs_expected_pct": d_info.get("sales_vs_expected_30d_pct", 100.0),
            },
            params,
            category=cat,
        )
        d_info["why_discount"] = why_disc

        photos_info = _lookup_product_photos(photo_idx, p)
        cached_ph = cached_photos_by_pid.get(pid) or {}
        prod_photo_url = (
            photos_info.get("product_photo_url")
            or photos_info.get("product_url")
            or photos_info.get("photo_product_url")
            or cached_ph.get("product")
        )
        finish_photo_url = (
            photos_info.get("finish_photo_url")
            or photos_info.get("finish_url")
            or photos_info.get("photo_finish_url")
            or cached_ph.get("finish")
        )
        photo_gallery_list = photos_info.get("gallery") or cached_ph.get("gallery") or []
        has_photos = {"product": bool(prod_photo_url), "finish": bool(finish_photo_url)}

        sem_data = evaluate_semaphores_and_alerts(
            p,
            s_info,
            r_info,
            d_info,
            exh_state,
            budget_result["categories"].get(cat),
            params,
            has_photos,
            as_of,
        )

        allowed_names = [s["store_name"] for s in st_status.values() if s["allowed"]]
        on_floor_names = [s["store_name"] for s in st_status.values() if s["state"] == "En piso"]
        dns_by_store = {s["store_code"]: s["days_on_floor_no_sale"] for s in st_status.values()}
        eligible_display_stores = [
            {
                "store_id": s["store_id"],
                "store_code": s["store_code"],
                "store_name": s["store_name"],
                "obligation": s["obligation"],
                "state": s["state"],
                "free_slots": store_occ_free_slots.get((s["store_id"], cat), 0),
            }
            for s in st_status.values()
            if s["allowed"] and s["state"] != "En piso"
        ]

        if (
            (sup.get("conditions_status") or "OK") == "Pendiente"
            or sup.get("payment_advance_pct") is None
            or sup.get("payment_delivery_pct") is None
            or sup.get("payment_credit_pct") is None
        ):
            sup_terms_str = "Pendiente"
        else:
            adv_p = int(round(float(sup.get("payment_advance_pct") or 0)))
            del_p = int(round(float(sup.get("payment_delivery_pct") or 0)))
            crd_p = int(round(float(sup.get("payment_credit_pct") or 0)))
            crd_d = int(round(float(sup.get("credit_days") or 0)))
            ev_lbl = sup.get("credit_event_label")
            sup_terms_str = f"{adv_p}% ant / {del_p}% ent / {crd_p}% créd ({crd_d}d)"
            if ev_lbl and crd_p > 0:
                sup_terms_str = f"{sup_terms_str} · {ev_lbl}"

        ccat = r_info.get("creata_category") or s_info.get("creata_category") or resolve_product_category(
            {**p, "supplier_type": sup.get("supplier_type")}
        )
        row_obj = {
            "id": pid,
            "sku": p["sku"],
            "supplier_sku": p.get("supplier_sku"),
            "photo_key": p.get("photo_key"),
            "name": p["name"],
            "dimensions": p.get("dimensions") or "",
            "category": cat,
            "subcategory": p.get("catalog_subcategory") or "",
            "top_subcategory_id": p.get("top_subcategory_id"),
            "top_subcategory_name": sc_info.get("name") or "",
            "model": p["model_name"],
            "collection": p.get("collection_name") or "",
            "supplier_id": p["supplier_id"],
            "supplier_name": sup.get("name", ""),
            "supplier_type": sup.get("origin") or "Sin definir",
            "supplier_origin": sup.get("origin"),
            "supplier_kind": sup.get("supplier_type") or "Producto",
            "supplier_currency": sup.get("currency"),
            "supplier_conditions_status": sup.get("conditions_status") or "OK",
            "supplier_credit_event": sup.get("credit_event_label"),
            "supplier_payment_terms": sup_terms_str,
            "status": p["status"],
            "creata_category": ccat,
            "creata_category_label": CREATA_CATEGORY_LABELS.get(ccat, ccat),
            "proposed_category": p.get("proposed_category"),
            "proposed_category_reason": p.get("proposed_category_reason") or "",
            "proposed_category_status": p.get("proposed_category_status") or "",
            "category_pinned": bool(p.get("category_pinned") or 0),
            "category_review_date": p.get("category_review_date"),
            "base_product_id": p.get("base_product_id"),
            "category_last_changed_at": p.get("category_last_changed_at"),
            "supplier_discontinued": bool(p.get("supplier_discontinued") or 0),
            "excluded_from_default_panel": ccat in PANEL_EXCLUDED_CATEGORIES,
            "formats": json_list(p.get("allowed_formats_json")),
            "format": ", ".join(json_list(p.get("allowed_formats_json"))),
            "cities": json_list(p.get("allowed_cities_json")),
            "city": ", ".join(json_list(p.get("allowed_cities_json"))),
            "characteristics": json_list(p.get("characteristics_json")),
            "is_top": s_info["is_top"],
            "is_top_auto": s_info["is_top_auto"],
            "is_top_manual": p.get("is_top_manual"),
            "top_differs_from_auto": s_info["top_differs_from_auto"],
            "is_set": bool(p.get("set_number")),
            "set_code": p.get("set_number"),
            "set_role": p.get("set_role"),
            "set_qty_per_set": p.get("set_qty_per_set", 1),
            "complete_sets_available": r_info.get("complete_sets_available"),
            "is_modular": bool(p.get("is_modular")),
            "replaces_product_id": p.get("replaces_product_id"),
            "first_exhibition_date": p.get("first_exhibition_date"),
            "trial_start_date": p.get("trial_start_date"),
            "rezagado_start_date": p.get("rezagado_start_date"),
            "baja_date": p.get("baja_date"),
            "photo_product_url": prod_photo_url,
            "photo_finish_url": finish_photo_url,
            "photo_gallery": photo_gallery_list,
            # Semáforo y alertas
            "semaphore": sem_data["overall"],
            "indicators": sem_data["indicators"],
            "unexhibited_semaphore": sem_data["unexhibited_semaphore"],
            "alerts": sem_data["alerts"],
            "alert_names": sem_data["alert_names"],
            # Exhibición y "Días en almacén sin exhibirse" (Complemento 11 dic Sec. 2)
            "exhibition_stores_allowed": allowed_names,
            "exhibition_stores_on_floor": on_floor_names,
            "exhibition_status_by_store": {s["store_code"]: s for s in st_status.values()},
            "exhibition_status_by_store_id": st_status,
            "days_on_floor_by_store": dns_by_store,
            "days_on_floor_no_sale": exh_state["max_days_no_sale_by_product"].get(pid, 0),
            "unexhibited_applies": bool(unexh_info.get("applies", False)),
            "days_without_display": unexh_info.get("days_without_display"),
            "unexhibited_variant": unexh_info.get("unexhibited_variant"),
            "unexhibited_no_prior_history": unexh_info.get("unexhibited_no_prior_history", False),
            "unexhibited_qty": unexh_info.get("unexhibited_qty", 0),
            "unexhibited_money_stopped": unexh_info.get("unexhibited_money_stopped", 0.0),
            "unexhibited_color": unexh_info.get("unexhibited_color", "gris"),
            "unexhibited_action": unexh_info.get("unexhibited_action", "Ninguna"),
            "store_bodega_unexhibited_days": unexh_info.get("store_bodega_unexhibited_days", {}),
            "eligible_display_stores": eligible_display_stores,
            "floor_display_events": floor_events_by_prod.get(pid, []),
            "trial_evaluation": exh_state["trial_eval_by_product"].get(pid),
            "substitute_comparison": exh_state["substitute_comparisons"].get(pid),
            # Venta (mensual, NUNCA diaria)
            "sales_6m": s_info["sales_6m"],
            "avg_monthly_sales": s_info["avg_monthly_sales"],
            "weighted_monthly_demand": s_info["weighted_monthly_demand"],
            "monthly_sales_adjusted": r_info["monthly_sales_adjusted"],
            "units_6m_clean": s_info["units_6m_clean"],
            "units_12m_clean": s_info["units_12m_clean"],
            "units_6m_base_discount": s_info["units_6m_base_discount"],
            "units_6m_mid_discount": s_info.get("units_6m_mid_discount", 0.0),
            "units_6m_aggressive_discount": s_info["units_6m_aggressive_discount"],
            "units_12m_mid_discount": s_info.get("units_12m_mid_discount", 0.0),
            "avg_discount_6m": s_info["avg_discount_6m"],
            "margin_generated_6m": s_info["margin_generated_6m"],
            "margin_generated_12m": s_info["margin_generated_12m"],
            "real_margin_after_discount_pct": s_info.get("real_margin_pct_12m"),
            "real_margin_landed_pct": s_info.get("real_margin_landed_pct_12m"),
            "below_cost_units_12m": s_info.get("below_cost_units_12m", 0.0),
            "below_cost_lines_12m": s_info.get("below_cost_lines_12m", 0),
            "below_cost_loss_mxn_12m": s_info.get("below_cost_loss_mxn_12m", 0.0),
            "list_price_changed": s_info.get("list_price_changed", False),
            "historical_list_prices": s_info.get("historical_list_prices"),
            "b2b_units_12m": s_info["b2b_units_12m"],
            "pieces_per_month_exhibited_6m": s_info["pieces_per_month_exhibited_6m"],
            "pieces_per_month_exhibited_12m": s_info["pieces_per_month_exhibited_12m"],
            "per_store_sales": s_info["per_store_sales"],
            "rotation_label": s_info["rotation_label"],
            "performance_label": s_info["performance_label"],
            "performance_label_changed": s_info["performance_label_changed"],
            "is_top_vaca": s_info["is_top_vaca"],
            "unclassified_peaks_count": s_info["unclassified_peaks_count"],
            "analysis_label": comm_info["label"],
            "analysis_short": comm_info["short_phrase"],
            "commercial_analysis": {
                "label": comm_info["label"],
                "short_text": comm_info["short_phrase"],
                "full_text": comm_info["full_analysis"],
                "recommended_action": comm_info["suggested_action"],
                "confidence": comm_info["confidence"],
                "signals": comm_info["signals"],
            },
            "chart_24m": s_info["chart_24m"],
            "sell_through": s_info["sell_through"],
            # Inventario
            "sell_from_store": r_info["sell_from_store"],
            "cedis_available": r_info["cedis_available"],
            "cedis_physical": r_info["cedis_physical"],
            "store_physical_total": r_info["store_physical_total"],
            "store_floor_total": r_info["store_floor_total"],
            "store_warehouse_total": r_info["store_warehouse_total"],
            "reserved_total": r_info["reserved_total"],
            "rezagados_qty": r_info["rezagados_qty"],
            "reparaciones_qty": r_info["reparaciones_qty"],
            "outlet_qty": r_info["outlet_qty"],
            "incompletos_qty": r_info["incompletos_qty"],
            "inventory_by_location": r_info["inventory_by_location"],
            "available_today": r_info["available_today"],
            "incoming_qty": r_info["incoming_for_inventory"],
            "incoming_for_customer": r_info["incoming_for_customer"],
            "overdue_90_qty": r_info["overdue_90_qty"],
            "has_overdue_po": r_info["has_overdue_po"],
            "has_overdue_90": r_info["has_overdue_po_90d"],
            "open_orders": r_info["open_orders"],
            "next_arrival_date": r_info["next_arrival_date"],
            "promo_cycle_at_arrival": r_info["promo_cycle_at_arrival"],
            "total_to_sell": r_info["total_to_sell"],
            "coverage_months": r_info["coverage_months"],
            # Resurtido
            "lead_time_days": r_info["lead_time_days"],
            "production_days": r_info["production_days"],
            "freight_days": r_info["freight_days"],
            "min_order_qty": int(p.get("min_order_qty") or 1),
            "order_multiple": int(p.get("order_multiple") or 1),
            "target_level": r_info["target_level"],
            "suggested_order_qty": r_info["suggested_order_qty"],
            "order_qty": r_info["effective_order_qty"],
            "order_qty_edited": p.get("manual_order_qty") is not None,
            "manual_order_qty_by": p.get("manual_order_qty_by"),
            "manual_order_qty_at": p.get("manual_order_qty_at"),
            "out_of_budget": r_info["out_of_budget"],
            "exhibition_pieces_added": r_info["exhibition_pieces_added"],
            "exhibition_lines": r_info["exhibition_lines"],
            "transfer_suggested_qty": r_info["transfer_suggested_qty"],
            "cbm": r_info["cbm_unit"],
            "order_cbm": r_info["order_cbm"],
            "order_cost": r_info["order_cost_landed"],
            "order_cost_supplier": r_info["order_cost_supplier"],
            "order_cost_freight": r_info["order_cost_freight"],
            "why_replenish": why_repl,
            "how_calculated": r_info["how_calculated"],
            # Precio y Descuento (sin IVA)
            "supplier_cost": r_info["supplier_cost"],
            "merchandise_cost": r_info["merchandise_cost"],
            "freight_pct": r_info["freight_pct"],
            "freight_cost": r_info["freight_cost"],
            "landed_cost": r_info["landed_unit_cost"],
            "list_price": r_info["list_price"],
            "markup": r_info["markup"],
            "current_discount_pct": d_info["current_discount_pct"],
            "net_price": d_info["current_net_price"],
            "margin_pct": d_info["current_margin_supplier_pct"],
            "margin_landed_pct": d_info["current_margin_landed_pct"],
            "suggested_discount_pct": d_info["suggested_discount_pct"],
            "next_discount_pct": d_info["next_discount_pct"],
            "next_net_price": d_info["next_net_price"],
            "next_margin_pct": d_info["next_margin_supplier_pct"],
            "maestra_discount_violation": d_info["maestra_discount_violation"],
            "maestra_margin_violation": d_info["maestra_margin_violation"],
            "discount_edited": d_info["discount_edited"],
            "dynamic_suggested_discount_pct": d_info["dynamic_suggested_discount_pct"],
            "price_sensitivity": d_info["price_sensitivity"],
            "price_sensitivity_is_estimate": d_info.get("price_sensitivity_is_estimate", False),
            "price_sensitivity_source": d_info.get("price_sensitivity_source", "sin_datos"),
            "rezagado_days": d_info["rezagado_days"],
            "why_discount": why_disc,
            # Calidad / Certificación / Extras
            "certified": not r_info["has_uncertified_data"] and len(r_info["missing_required_fields"]) == 0,
            "uncertified_fields": r_info["uncertified_fields"],
            "missing_fields": r_info["missing_required_fields"],
            "comments_count": comments_counts.get(pid, 0),
            "onboarding_approved": bool(p.get("onboarding_approved")),
        }
        panel_rows.append(row_obj)
        panel_by_prod[pid] = row_obj

    # 8. Lista de liberación, Calendario de pagos y 11 Reportes de Análisis + Resumen mensual
    release_list = build_release_list(
        products_by_id, sales_by_prod, repl_result["by_product"], disc_result["by_product"], exh_state, params
    )
    payment_calendar = compute_payment_calendar(
        conn, params, repl_result["by_product"], products_by_id, as_of=as_of, shared_data=sd
    )
    analytics_result = compute_analytics_reports(
        conn,
        params,
        sales_result,
        exh_state,
        repl_result,
        disc_result,
        narrative_adapter=adapter,
        as_of=as_of,
        shared_data=sd,
    )

    # 9. KPIs globales para Inicio
    total_inv_cost = round(
        sum(
            (r["total_physical_sellable"] + r["rezagados_qty"]) * r["landed_unit_cost"]
            for r in repl_result["by_product"].values()
        ),
        2,
    )
    total_gross_cap = sum(max(0.0, b["gross_cap"]) for b in budget_result["categories"].values())
    total_used_cost = sum(b["used_cost"] for b in budget_result["categories"].values())
    budget_used_pct = (
        round((total_used_cost / total_gross_cap * 100.0), 1)
        if total_gross_cap > 0
        else (100.0 if total_used_cost > 0 else 0.0)
    )
    red_count = sum(1 for row in panel_rows if row["semaphore"]["color"] == "rojo")
    top_stockout_count = sum(1 for row in panel_rows if row["is_top"] and row["available_today"] <= 0)
    certified_pct = _compute_certification_pct(products, suppliers)
    overdue_90_count = sum(1 for o in repl_result["overdue_orders"] if o["over_90_days"])
    unexh_red_days = int(params("unexhibited_red_days"))
    unexhibited_60d_rows = [
        row for row in panel_rows
        if row.get("unexhibited_applies") and row.get("days_without_display") is not None and row["days_without_display"] >= unexh_red_days
    ]
    unexhibited_60d_count = len(unexhibited_60d_rows)
    unexhibited_60d_cost_mxn = round(
        sum(float(row.get("unexhibited_money_stopped") or 0.0) for row in unexhibited_60d_rows),
        2,
    )

    summary_kpis = {
        "as_of_date": as_of.isoformat(),
        "total_products": len(panel_rows),
        "total_inventory_cost": total_inv_cost,
        "budget_used_pct": budget_used_pct,
        "products_in_red": red_count,
        "products_in_red_pct": round((red_count / max(1, len(panel_rows))) * 100.0, 1),
        "top_stockout_count": top_stockout_count,
        "certified_data_pct": certified_pct,
        "overdue_orders_count": len(repl_result["overdue_orders"]),
        "overdue_90_orders_count": overdue_90_count,
        "unclassified_peaks_count": analytics_result["reports"]["picos_proyectos"]["unclassified_count"],
        "open_tasks_count": open_tasks_count,
        "unexhibited_60d_count": unexhibited_60d_count,
        "unexhibited_60d_cost_mxn": unexhibited_60d_cost_mxn,
    }

    active_panel_rows = filter_active_panel_rows(panel_rows, include_excluded=False)
    bundle = {
        "computed_at": computed_at,
        "as_of": as_of.isoformat(),
        "panel_rows": panel_rows,
        "active_panel_rows": active_panel_rows,
        "panel_by_product": panel_by_prod,
        "budgets": budget_result,
        "release_list": release_list,
        "payment_calendar": payment_calendar,
        "supplier_consolidation": repl_result["supplier_consolidation"],
        "overdue_orders": repl_result["overdue_orders"],
        "upcoming_arrivals_15d": repl_result["upcoming_arrivals_15d"],
        "exhibition": exh_state,
        "discounts": disc_result,
        "analytics": analytics_result,
        "summary_kpis": summary_kpis,
    }

    # 10. Persistir caché compacta en SQLite en bloque (eliminando archivados/obsoletos)
    if write_cache:
        conn.execute("DELETE FROM panel_cache WHERE product_id NOT IN (SELECT id FROM products WHERE archived = 0)")
        cache_tuples = [
            (
                row["id"],
                computed_at,
                row["semaphore"]["color"],
                row["indicators"]["disponibilidad"]["color"],
                row["indicators"]["exceso"]["color"],
                row["indicators"]["exhibicion"]["color"],
                1 if row["is_top"] else 0,
                row["performance_label"],
                row["rotation_label"],
                row["coverage_months"],
                row["suggested_order_qty"],
                row["suggested_discount_pct"],
                row["available_today"],
                row["incoming_qty"],
                row["total_to_sell"],
                1 if row["has_overdue_po"] else 0,
                1 if row["has_overdue_90"] else 0,
                1 if row["out_of_budget"] else 0,
                len(row["alerts"]),
                len(row["uncertified_fields"]),
                _compact_row_for_db(row),
            )
            for row in panel_rows
        ]
        conn.executemany(
            """
            INSERT OR REPLACE INTO panel_cache (
                product_id, computed_at, semaphore_overall, semaphore_availability,
                semaphore_excess, semaphore_exhibition, is_top, performance_label,
                rotation_label, coverage_months, suggested_order_qty, suggested_discount_pct,
                available_today, on_the_way_inventory, total_to_sell,
                has_overdue_po, has_overdue_po_90d, out_of_budget,
                alerts_count, uncertified_count, metrics_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            cache_tuples,
        )

        active_cats = list(budget_result["categories"].keys())
        if active_cats:
            placeholders = ",".join("?" for _ in active_cats)
            conn.execute(f"DELETE FROM budget_cache WHERE category NOT IN ({placeholders})", active_cats)
        else:
            conn.execute("DELETE FROM budget_cache")

        conn.executemany(
            "INSERT OR REPLACE INTO budget_cache (category, computed_at, data_json) VALUES (?, ?, ?)",
            [
                (cat, computed_at, json.dumps(bcat, ensure_ascii=False, separators=(",", ":")))
                for cat, bcat in budget_result["categories"].items()
            ],
        )

        conn.executemany(
            "UPDATE top_subcategories SET auto_proposed_size = ?, updated_at = ? WHERE id = ?",
            [(sc_meta["auto_proposed_size"], computed_at, sc_id) for sc_id, sc_meta in sales_result["subcategories"].items()],
        )
        conn.commit()

        db_key = _conn_db_key(conn)
        _bump_local_rev(db_key)
        sig = _fast_cache_signature(conn)
        slim_rows = [strip_row_for_table(r) for r in panel_rows]
        with _CACHE_LOCK:
            _PANEL_MEM_CACHE[db_key] = (sig, slim_rows)
            _BUDGET_MEM_CACHE[db_key] = (sig, budget_result["categories"])
            if param_overrides is None:
                _BUNDLE_MEM_CACHE[db_key] = (sig, bundle)

    return bundle


def load_cached_panel(
    conn: sqlite3.Connection,
    *,
    include_excluded: bool = True,
) -> List[Dict[str, Any]]:
    """Lee las filas compactas de `panel_cache` (<2 ms en RAM); nunca escribe si ya hay caché.
    Si `include_excluded=False`, omite TALLER, SERV y ARCHIVADO sin tocar `products.archived`.
    """
    sig = _fast_cache_signature(conn)
    db_key, has_panel = sig[0], sig[1]
    if not has_panel:
        res = recompute_all(conn, write_cache=True)
        base_slim = [strip_row_for_table(r) for r in res["panel_rows"]]
        return filter_active_panel_rows(base_slim, include_excluded=include_excluded)

    with _CACHE_LOCK:
        cached = _PANEL_MEM_CACHE.get(db_key)
        if cached and cached[0] == sig:
            return filter_active_panel_rows(cached[1], include_excluded=include_excluded)

    rows = conn.execute("SELECT metrics_json FROM panel_cache ORDER BY product_id").fetchall()
    hydrated = [_hydrate_cached_row(r["metrics_json"]) for r in rows]
    with _CACHE_LOCK:
        _PANEL_MEM_CACHE[db_key] = (sig, hydrated)
    return filter_active_panel_rows(hydrated, include_excluded=include_excluded)


def load_cached_budgets(conn: sqlite3.Connection) -> Dict[str, Dict[str, Any]]:
    """Lee el presupuesto precalculado por categoría de `budget_cache` (<1 ms en RAM)."""
    sig = _fast_cache_signature(conn)
    db_key, has_panel, b_cnt = sig[0], sig[1], sig[3]
    if not has_panel or b_cnt == 0:
        return recompute_all(conn, write_cache=True)["budgets"]["categories"]

    with _CACHE_LOCK:
        cached = _BUDGET_MEM_CACHE.get(db_key)
        if cached and cached[0] == sig:
            return cached[1]

    rows = conn.execute("SELECT category, data_json FROM budget_cache ORDER BY category").fetchall()
    hydrated = {r["category"]: json.loads(r["data_json"]) for r in rows}
    with _CACHE_LOCK:
        _BUDGET_MEM_CACHE[db_key] = (sig, hydrated)
    return hydrated


def load_cached_panel_row(conn: sqlite3.Connection, product_id: int) -> Optional[Dict[str, Any]]:
    """Lee una sola fila compacta de `panel_cache` por clave primaria (<2 ms)."""
    db_key = _conn_db_key(conn)
    sig = _fast_cache_signature(conn)
    with _CACHE_LOCK:
        cached = _PANEL_MEM_CACHE.get(db_key)
        if cached and cached[0] == sig:
            for r in cached[1]:
                if r["id"] == product_id:
                    return dict(r)
    row = conn.execute("SELECT metrics_json FROM panel_cache WHERE product_id = ?", (product_id,)).fetchone()
    if not row:
        return None
    return _hydrate_cached_row(row["metrics_json"])


def get_product_detail(conn: sqlite3.Connection, product_id: int) -> Optional[Dict[str, Any]]:
    """Devuelve la ficha completa de UN solo producto (<10 ms) hidratando bajo demanda:
    `chart_24m`, `how_calculated`, `inventory_by_location`, `open_orders`, `per_store_sales`,
    `commercial_analysis` (con `signals`) y `exhibition_status_by_store_id`.
    """
    db_key = _conn_db_key(conn)
    sig = _fast_cache_signature(conn)

    # Ruta ultrarrápida (<0.2 ms): si el bundle completo ya está en RAM, devolver copia directa
    with _CACHE_LOCK:
        b_cached = _BUNDLE_MEM_CACHE.get(db_key)
        if b_cached and b_cached[0] == sig:
            full_row = b_cached[1].get("panel_by_product", {}).get(product_id)
            if full_row is not None:
                return dict(full_row)

    # Ruta fría individual (<10-75 ms, sin leer los otros 4,257 productos)
    base_row = load_cached_panel_row(conn, product_id)
    if base_row is None:
        return None
    if "exhibition_status_by_store_id" not in base_row and isinstance(base_row.get("exhibition_status_by_store"), dict):
        base_row["exhibition_status_by_store_id"] = {
            int(v["store_id"]): v
            for v in base_row["exhibition_status_by_store"].values()
            if isinstance(v, dict) and v.get("store_id") is not None
        }

    params = load_param_resolver(conn)
    as_of = get_as_of_date(conn)
    days_per_month = float(params("days_per_month"))

    # 1. Gráfica 24 meses
    if not base_row.get("chart_24m"):
        base_row["chart_24m"] = build_single_product_chart_24m(conn, product_id, params, as_of=as_of)

    # 2. Inventario por ubicación
    if not base_row.get("inventory_by_location"):
        inv_rows = conn.execute(
            """
            SELECT ib.qty_physical, ib.qty_reserved,
                   l.id AS location_id, l.code AS location_code, l.name AS location_name,
                   l.location_type, l.store_id
            FROM inventory_balances ib
            JOIN locations l ON l.id = ib.location_id
            WHERE ib.product_id = ? AND (ib.qty_physical > 0 OR ib.qty_reserved > 0)
            ORDER BY l.id
            """,
            (product_id,),
        ).fetchall()
        base_row["inventory_by_location"] = [
            {
                "location_id": r["location_id"],
                "location_code": r["location_code"],
                "location_name": r["location_name"],
                "location_type": r["location_type"],
                "store_id": r["store_id"],
                "qty_physical": int(round(float(r["qty_physical"] or 0))),
                "qty_reserved": int(round(float(r["qty_reserved"] or 0))),
                "qty_available": int(round(max(0.0, float(r["qty_physical"] or 0) - float(r["qty_reserved"] or 0)))),
            }
            for r in inv_rows
        ]

    # 3. Órdenes abiertas
    if not base_row.get("open_orders"):
        ex90_enabled = bool(params("exclude_po_overdue_enabled"))
        ex90_days = int(params("exclude_po_overdue_days"))
        eta_over = int(params("overdue_po_estimated_eta_days"))
        po_rows = conn.execute(
            """
            SELECT pol.*, po.po_number, po.supplier_id, po.order_date, po.original_promised_date,
                   po.current_promised_date, po.is_for_customer_order AS po_cust, s.name AS supplier_name
            FROM purchase_order_lines pol
            JOIN purchase_orders po ON po.id = pol.po_id
            JOIN suppliers s ON s.id = po.supplier_id
            WHERE pol.product_id = ? AND po.status IN ('draft', 'open', 'partial') AND pol.line_status IN ('open', 'partial')
            ORDER BY po.current_promised_date ASC
            """,
            (product_id,),
        ).fetchall()
        open_orders = []
        for pol in po_rows:
            rem = max(0.0, float(pol["qty_ordered"] or 0) - float(pol["qty_received"] or 0))
            if rem <= 0:
                continue
            prom = parse_date(pol["current_promised_date"])
            d_over = (as_of - prom).days if prom else 0
            is_over = d_over > 0
            is_over90 = d_over > ex90_days
            is_cust = bool(pol["po_cust"] or pol["is_for_customer_order"])
            est_eta = (as_of + timedelta(days=eta_over)) if is_over else (prom or (as_of + timedelta(days=30)))
            open_orders.append({
                "po_id": pol["po_id"],
                "po_line_id": pol["id"],
                "po_number": pol["po_number"],
                "supplier_id": pol["supplier_id"],
                "supplier_name": pol["supplier_name"],
                "product_id": product_id,
                "sku": base_row["sku"],
                "product_name": base_row["name"],
                "qty_ordered": int(round(float(pol["qty_ordered"] or 0))),
                "qty_received": int(round(float(pol["qty_received"] or 0))),
                "qty_pending": int(round(rem)),
                "unit_cost": float(pol["unit_cost"] or 0),
                "order_date": pol["order_date"],
                "original_promised_date": pol["original_promised_date"],
                "expected_date": pol["current_promised_date"],
                "estimated_eta": est_eta.isoformat(),
                "days_overdue": max(0, d_over),
                "is_overdue": is_over,
                "over_90_days": is_over90,
                "is_for_customer_order": is_cust,
                "excluded_by_d2": bool(ex90_enabled and is_over90 and not is_cust),
                "actions": ["Cancelar orden", "Exigir fecha al proveedor"] if is_over else [],
            })
        base_row["open_orders"] = open_orders

    # 4. Ventas por tienda (6m)
    if not base_row.get("per_store_sales"):
        d_180 = (as_of - timedelta(days=180)).isoformat()
        st_rows = conn.execute(
            """
            SELECT st.id AS store_id, st.code AS store_code, st.name AS store_name,
                   COALESCE(SUM(CASE WHEN sh.is_return = 1 THEN -ABS(sh.units) ELSE sh.units END), 0) AS u6,
                   MAX(CASE WHEN sh.units > 0 AND sh.is_return = 0 THEN sh.sale_date END) AS last_dt
            FROM stores st
            LEFT JOIN sales_history sh ON sh.store_id = st.id AND sh.product_id = ?
                AND sh.channel = 'Tienda' AND COALESCE(sh.order_status, '') != 'Informativo'
                AND sh.sale_date >= ?
            WHERE st.active = 1
            GROUP BY st.id
            """,
            (product_id, d_180),
        ).fetchall()
        base_row["per_store_sales"] = {
            int(r["store_id"]): {
                "store_id": int(r["store_id"]),
                "store_code": r["store_code"],
                "store_name": r["store_name"],
                "units_6m": round(max(0.0, float(r["u6"] or 0.0)), 1),
                "avg_monthly": round(max(0.0, float(r["u6"] or 0.0)) / 6.0, 2),
                "last_sale_date": r["last_dt"],
            }
            for r in st_rows
        }

    # 5. Cómo se calculó ("how_calculated")
    if not base_row.get("how_calculated"):
        cat = base_row.get("category")
        target_days = int(params("inventory_target_days", category=cat))
        lt_days = int(base_row.get("lead_time_days") or 0)
        base_row["how_calculated"] = {
            "sku": base_row["sku"],
            "product_name": base_row["name"],
            "category": cat,
            "sell_from_store_rule": (
                "Sí (existencia en piso y bodega de tiendas suma a Disponible hoy)"
                if base_row.get("sell_from_store")
                else "No (se entrega desde CEDIS; piso de tienda es exhibición y no suma a Disponible hoy)"
            ),
            "demand": {
                "sales_6m_monthly": base_row.get("sales_6m", []),
                "avg_monthly_clean": base_row.get("avg_monthly_sales", 0.0),
                "weighted_monthly_model_share": base_row.get("weighted_monthly_demand", 0.0),
                "monthly_sales_adjusted": base_row.get("monthly_sales_adjusted", 0.0),
            },
            "lead_time": {
                "production_days": base_row.get("production_days", 0),
                "freight_days": base_row.get("freight_days", 0),
                "total_days": lt_days,
                "target_inventory_days": target_days,
                "coverage_horizon_months": round((lt_days + target_days) / days_per_month, 1) if days_per_month else 0.0,
            },
            "inventory_position": {
                "cedis_available": base_row.get("cedis_available", 0),
                "store_warehouse_available": base_row.get("store_warehouse_total", 0),
                "store_floor_physical": base_row.get("store_floor_total", 0),
                "reserved_total": base_row.get("reserved_total", 0),
                "available_today": base_row.get("available_today", 0),
                "incoming_for_inventory": base_row.get("incoming_qty", 0),
                "incoming_for_customer_excluded": base_row.get("incoming_for_customer", 0),
                "overdue_90_excluded_d2": base_row.get("overdue_90_qty", 0),
                "total_to_sell": base_row.get("total_to_sell", 0),
                "coverage_months": base_row.get("coverage_months"),
            },
            "target_and_adjustments": {
                "exhibition_pieces_added": base_row.get("exhibition_pieces_added", 0),
                "target_level": base_row.get("target_level", 0),
                "suggested_order_qty": base_row.get("suggested_order_qty", 0),
                "out_of_budget": base_row.get("out_of_budget", False),
                "adjustments": [],
            },
            "costs_without_iva": {
                "supplier_name": base_row.get("supplier_name", ""),
                "origin": base_row.get("supplier_type", "nacional"),
                "supplier_cost": base_row.get("supplier_cost", 0),
                "merchandise_cost": base_row.get("merchandise_cost", 0),
                "freight_pct": base_row.get("freight_pct", 0),
                "freight_cost": base_row.get("freight_cost", 0),
                "landed_unit_cost": base_row.get("landed_cost", 0),
                "order_cost_landed": base_row.get("order_cost", 0),
                "order_cbm": base_row.get("order_cbm", 0),
            },
            "uncertified_fields": base_row.get("uncertified_fields", []),
        }

    # 6. Historial de piso (`floor_display_events`) para la ficha (Complemento 11 dic Sec. 2 pág. 3)
    if "floor_display_events" not in base_row:
        try:
            ev_rows = rows_to_dicts(
                conn.execute(
                    """
                    SELECT product_id, store_id, event_type, event_date, qty_after, notes, source
                    FROM floor_display_events
                    WHERE product_id = ?
                    ORDER BY event_date DESC, id DESC
                    LIMIT 50
                    """,
                    (product_id,),
                ).fetchall()
            )
            base_row["floor_display_events"] = ev_rows
        except sqlite3.OperationalError:
            base_row["floor_display_events"] = []

    # 7. Historial de precios de lista detectados en ventas históricas (Complemento 11 dic Sec. 3 pág. 4)
    if "historical_list_prices" not in base_row:
        lp_rows = conn.execute(
            """
            SELECT substr(sale_date, 1, 7) AS ym,
                   AVG(CASE WHEN COALESCE(price_includes_iva, 0) = 1 THEN list_price_unit / ? ELSE list_price_unit END) AS avg_lp
            FROM sales_history
            WHERE product_id = ? AND is_return = 0 AND COALESCE(order_status, '') != 'Informativo'
              AND COALESCE(discount_valid, 1) = 1
              AND list_price_unit IS NOT NULL AND list_price_unit > 0
            GROUP BY ym
            ORDER BY ym
            """,
            (1.0 + float(params("iva_rate") or 0.16), product_id),
        ).fetchall()
        if lp_rows:
            series = [{"month": r["ym"], "list_price": round(float(r["avg_lp"]), 2)} for r in lp_rows]
            vals = [x["list_price"] for x in series]
            first_lp, last_lp = vals[0], vals[-1]
            chg_pct = round(((last_lp - first_lp) / first_lp * 100.0), 1) if first_lp > 0 else 0.0
            base_row["historical_list_prices"] = {
                "min_price": min(vals),
                "max_price": max(vals),
                "first_price": first_lp,
                "latest_price": last_lp,
                "changed": abs(chg_pct) >= 2.0,
                "change_pct": chg_pct,
                "series": series,
            }
        else:
            base_row["historical_list_prices"] = None

    # 8. Tiendas permitidas elegibles para exhibirlo con espacio disponible (Complemento 11 dic Sec. 2 pág. 3)
    if "eligible_display_stores" not in base_row:
        cat = base_row.get("category") or ""
        cap_by_store = {
            int(r["store_id"]): int(r["capacity_pieces"] or 0)
            for r in conn.execute(
                "SELECT store_id, capacity_pieces FROM store_capacities WHERE category = ?",
                (cat,),
            ).fetchall()
        }
        occ_by_store = {
            int(r["store_id"]): int(round(float(r["occ"] or 0.0)))
            for r in conn.execute(
                """
                SELECT l.store_id, SUM(ib.qty_physical) AS occ
                FROM inventory_balances ib
                JOIN locations l ON l.id = ib.location_id
                JOIN products p ON p.id = ib.product_id
                WHERE l.location_type = 'store_floor' AND l.store_id IS NOT NULL
                  AND p.archived = 0 AND p.category = ? AND ib.qty_physical > 0
                GROUP BY l.store_id
                """,
                (cat,),
            ).fetchall()
        }
        rsv_by_store = {
            int(r["store_id"]): int(r["cnt"] or 0)
            for r in conn.execute(
                """
                SELECT er.store_id, COUNT(*) AS cnt
                FROM exhibition_reservations er
                JOIN products p ON p.id = er.enter_product_id
                WHERE er.status = 'apartado' AND p.category = ?
                GROUP BY er.store_id
                """,
                (cat,),
            ).fetchall()
        }
        st_dict = base_row.get("exhibition_status_by_store") or {}
        elig = []
        for s in st_dict.values():
            if isinstance(s, dict) and s.get("allowed") and s.get("state") != "En piso":
                sid_s = int(s["store_id"])
                cap_s = cap_by_store.get(sid_s, 0)
                occ_s = occ_by_store.get(sid_s, 0)
                rsv_s = rsv_by_store.get(sid_s, 0)
                free_s = max(0, cap_s - occ_s - rsv_s) if cap_s > 0 else 0
                elig.append({
                    "store_id": sid_s,
                    "store_code": s.get("store_code"),
                    "store_name": s.get("store_name"),
                    "obligation": s.get("obligation"),
                    "state": s.get("state"),
                    "free_slots": free_s,
                })
        base_row["eligible_display_stores"] = elig

    return base_row


def get_pipeline_bundle(conn: sqlite3.Connection, *, allow_write: bool = False) -> Dict[str, Any]:
    """Devuelve el bundle completo en RAM con lock single-flight (cero escrituras en GET)."""
    sig = _fast_cache_signature(conn)
    db_key = sig[0]
    with _CACHE_LOCK:
        cached = _BUNDLE_MEM_CACHE.get(db_key)
        if cached and cached[0] == sig:
            return cached[1]

    db_lock = _get_db_lock(db_key)
    with db_lock:
        sig = _fast_cache_signature(conn)
        with _CACHE_LOCK:
            cached = _BUNDLE_MEM_CACHE.get(db_key)
            if cached and cached[0] == sig:
                return cached[1]

        need_write = allow_write and (sig[1] == 0 or sig[3] == 0)
        bundle = recompute_all(conn, write_cache=need_write, auto_sync_photos=False)
        new_sig = _fast_cache_signature(conn)
        with _CACHE_LOCK:
            _BUNDLE_MEM_CACHE[db_key] = (new_sig, bundle)
            if db_key not in _PANEL_MEM_CACHE or _PANEL_MEM_CACHE[db_key][0] != new_sig:
                slim_rows = [strip_row_for_table(r) for r in bundle["panel_rows"]]
                _PANEL_MEM_CACHE[db_key] = (new_sig, slim_rows)
            _BUDGET_MEM_CACHE[db_key] = (new_sig, bundle["budgets"]["categories"])
        return bundle


def warm_caches(conn: sqlite3.Connection, *, include_bundle: bool = True) -> Dict[str, Any]:
    """Precalienta cachés en RAM al arrancar el servidor para que todo GET sea instantáneo."""
    t0 = time.perf_counter()
    sig = _fast_cache_signature(conn)
    if sig[1] == 0 or sig[3] == 0:
        bundle = recompute_all(conn, write_cache=True, auto_sync_photos=False)
        return {
            "warmed_from": "recompute_all",
            "products": len(bundle["panel_rows"]),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    panel_rows = load_cached_panel(conn)
    budgets = load_cached_budgets(conn)
    if include_bundle:
        get_pipeline_bundle(conn, allow_write=False)
    return {
        "warmed_from": "cache",
        "products": len(panel_rows),
        "categories": len(budgets),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }


def schedule_background_recompute(db_path: Optional[str], delay_seconds: float = 1.5) -> None:
    """Programa un `recompute_all` completo asíncrono con debounce en hilo daemon (no bloquea HTTP)."""
    if not db_path or db_path == ":memory:":
        return
    key = str(db_path)

    def _run():
        conn = None
        try:
            conn = get_connection(key)
            db_lock = _get_db_lock(key)
            with db_lock:
                recompute_all(conn, write_cache=True, auto_sync_photos=False)
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    with _CACHE_LOCK:
        old = _BG_TIMERS.pop(key, None)
        if old is not None:
            old.cancel()
        timer = threading.Timer(delay_seconds, _run)
        timer.daemon = True
        _BG_TIMERS[key] = timer
        timer.start()


def recompute_products_incremental(
    conn: sqlite3.Connection,
    product_ids: Iterable[int],
    *,
    schedule_full_bg: bool = True,
) -> Dict[str, Any]:
    """Recálculo incremental (<30 ms) para uno o varios productos recién editados.

    Actualiza únicamente las filas afectadas en `panel_cache`, las categorías afectadas en
    `budget_cache` y sincroniza los cachés en RAM sin bloquear por un `recompute_all` de 4,258 SKUs.
    Opcionalmente agenda un refresco completo en segundo plano para reglas cruzadas (Top/sets/análisis).
    """
    pids = sorted({int(x) for x in product_ids if x is not None})
    if not pids:
        return {"updated_ids": [], "categories_updated": []}

    params = load_param_resolver(conn)
    now = now_iso()
    placeholders = ",".join("?" for _ in pids)
    prod_rows = rows_to_dicts(
        conn.execute(f"SELECT * FROM products WHERE id IN ({placeholders}) AND archived = 0", pids).fetchall()
    )
    if not prod_rows:
        return {"updated_ids": [], "categories_updated": []}

    sup_ids = sorted({p["supplier_id"] for p in prod_rows if p.get("supplier_id")})
    sup_ph = ",".join("?" for _ in sup_ids)
    suppliers = (
        {s["id"]: s for s in rows_to_dicts(conn.execute(f"SELECT * FROM suppliers WHERE id IN ({sup_ph})", sup_ids).fetchall())}
        if sup_ids
        else {}
    )

    existing_cache_rows = {
        int(r["product_id"]): _hydrate_cached_row(r["metrics_json"])
        for r in conn.execute(
            f"SELECT product_id, metrics_json FROM panel_cache WHERE product_id IN ({placeholders})", pids
        ).fetchall()
    }

    # Si algún producto no estaba en panel_cache (ej. alta nueva), hacer recompute completo
    if len(existing_cache_rows) < len(prod_rows):
        res = recompute_all(conn, write_cache=True, auto_sync_photos=False)
        return {"updated_ids": pids, "categories_updated": list(res["budgets"]["categories"].keys()), "mode": "full"}

    updated_rows: Dict[int, Dict[str, Any]] = {}
    affected_cats: set = set()
    cat_order_cost_delta: Dict[str, float] = defaultdict(float)

    for p in prod_rows:
        pid = p["id"]
        cat = p["category"]
        affected_cats.add(cat)
        row = dict(existing_cache_rows[pid])
        sup = suppliers.get(p["supplier_id"], {"name": row.get("supplier_name", ""), "origin": row.get("supplier_origin")})
        costs = compute_product_costs(p, sup, params)

        old_order_cost = float(row.get("order_cost") or 0.0)
        cbm_unit = float(p["cbm"]) if p.get("cbm") is not None and float(p["cbm"]) > 0 else float(params("default_cbm_per_piece", category=cat))
        eff_qty = (
            int(round(float(p["manual_order_qty"])))
            if p.get("manual_order_qty") is not None
            else int(round(float(row.get("suggested_order_qty") or 0)))
        )
        new_order_cost = round(eff_qty * costs["landed_cost"], 2)
        cat_order_cost_delta[cat] += (new_order_cost - old_order_cost)

        curr_disc = float(p.get("current_discount_pct") if p.get("current_discount_pct") is not None else row.get("current_discount_pct", 20.0))
        sug_disc = float(row.get("suggested_discount_pct") if row.get("suggested_discount_pct") is not None else curr_disc)
        next_disc = float(p["manual_discount_pct"]) if p.get("manual_discount_pct") is not None else sug_disc
        list_p = costs["list_price"]
        sup_c = costs["supplier_cost"]
        landed_c = costs["landed_cost"]

        curr_margin = round(compute_margin_pct(list_p, curr_disc, sup_c), 1)
        curr_margin_landed = round(compute_margin_pct(list_p, curr_disc, landed_c), 1)
        next_margin = round(compute_margin_pct(list_p, next_disc, sup_c), 1)
        next_net_price = round(list_p * (1.0 - next_disc / 100.0), 2)
        maestra_max_d = float(params("maestra_max_discount_pct", category=cat))
        maestra_min_m = float(params("maestra_min_margin_pct", category=cat))
        ccat_inc = resolve_product_category({**p, "supplier_type": sup.get("supplier_type")})
        is_maestra = p["status"] == "Maestra" or ccat_inc in ("EXMAE", "TOP")
        no_unexh_inc = p["status"] in ("Bajo pedido", "Baja", "Sustituto") or ccat_inc in ("SPEC", "PROJECT", "TALLER", "SERV", "ARCHIVADO")

        row.update({
            "supplier_sku": p.get("supplier_sku"),
            "dimensions": p.get("dimensions") or "",
            "status": p["status"],
            "creata_category": ccat_inc,
            "creata_category_label": CREATA_CATEGORY_LABELS.get(ccat_inc, ccat_inc),
            "proposed_category": p.get("proposed_category"),
            "proposed_category_reason": p.get("proposed_category_reason") or "",
            "proposed_category_status": p.get("proposed_category_status") or "",
            "category_pinned": bool(p.get("category_pinned") or 0),
            "category_review_date": p.get("category_review_date"),
            "base_product_id": p.get("base_product_id"),
            "category_last_changed_at": p.get("category_last_changed_at"),
            "supplier_discontinued": bool(p.get("supplier_discontinued") or 0),
            "excluded_from_default_panel": ccat_inc in PANEL_EXCLUDED_CATEGORIES,
            "formats": json_list(p.get("allowed_formats_json")),
            "format": ", ".join(json_list(p.get("allowed_formats_json"))),
            "cities": json_list(p.get("allowed_cities_json")),
            "city": ", ".join(json_list(p.get("allowed_cities_json"))),
            "characteristics": json_list(p.get("characteristics_json")),
            "is_top_manual": p.get("is_top_manual"),
            "is_top": True if ccat_inc == "TOP" else (bool(int(p["is_top_manual"])) if p.get("is_top_manual") is not None else row.get("is_top", False)),
            "replaces_product_id": p.get("replaces_product_id"),
            "set_code": p.get("set_number"),
            "set_role": p.get("set_role"),
            "set_qty_per_set": p.get("set_qty_per_set", 1),
            "is_set": bool(p.get("set_number")),
            "min_order_qty": int(p.get("min_order_qty") or 1),
            "order_multiple": int(p.get("order_multiple") or 1),
            "production_days": int(p["production_days"]) if p.get("production_days") is not None else row.get("production_days", 35),
            "cbm": round(cbm_unit, 3),
            "order_qty": eff_qty,
            "order_qty_edited": p.get("manual_order_qty") is not None,
            "manual_order_qty_by": p.get("manual_order_qty_by"),
            "manual_order_qty_at": p.get("manual_order_qty_at"),
            "order_cbm": round(eff_qty * cbm_unit, 3),
            "order_cost": new_order_cost,
            "order_cost_supplier": round(eff_qty * costs["merchandise_cost"], 2),
            "order_cost_freight": round(eff_qty * costs["freight_cost"], 2),
            "supplier_cost": sup_c,
            "merchandise_cost": costs["merchandise_cost"],
            "freight_pct": costs["freight_pct"],
            "freight_cost": costs["freight_cost"],
            "landed_cost": landed_c,
            "list_price": list_p,
            "markup": costs["markup"],
            "current_discount_pct": curr_disc,
            "net_price": round(list_p * (1.0 - curr_disc / 100.0), 2),
            "margin_pct": curr_margin,
            "margin_landed_pct": curr_margin_landed,
            "next_discount_pct": next_disc,
            "next_net_price": next_net_price,
            "next_margin_pct": next_margin,
            "maestra_discount_violation": is_maestra and next_disc > maestra_max_d,
            "maestra_margin_violation": is_maestra and list_p > 0 and sup_c > 0 and next_margin < maestra_min_m,
            "discount_edited": p.get("manual_discount_pct") is not None,
            "unexhibited_applies": False if no_unexh_inc else bool(row.get("unexhibited_applies", False)),
        })
        if no_unexh_inc:
            row.update({
                "days_without_display": None,
                "unexhibited_variant": None,
                "unexhibited_no_prior_history": False,
                "unexhibited_qty": 0,
                "unexhibited_money_stopped": 0.0,
                "unexhibited_color": "gris",
                "unexhibited_action": "Ninguna",
            })
        updated_rows[pid] = row

    # Persistir solo las filas modificadas en `panel_cache` (incluyendo todas las columnas SQL indexadas)
    conn.executemany(
        """
        UPDATE panel_cache
        SET computed_at = ?,
            semaphore_overall = ?,
            semaphore_availability = ?,
            semaphore_excess = ?,
            semaphore_exhibition = ?,
            is_top = ?,
            performance_label = ?,
            rotation_label = ?,
            coverage_months = ?,
            suggested_order_qty = ?,
            suggested_discount_pct = ?,
            available_today = ?,
            on_the_way_inventory = ?,
            total_to_sell = ?,
            has_overdue_po = ?,
            has_overdue_po_90d = ?,
            out_of_budget = ?,
            alerts_count = ?,
            uncertified_count = ?,
            metrics_json = ?
        WHERE product_id = ?
        """,
        [
            (
                now,
                (r.get("semaphore") or {}).get("color") or "gris",
                ((r.get("indicators") or {}).get("disponibilidad") or {}).get("color") or "gris",
                ((r.get("indicators") or {}).get("exceso") or {}).get("color") or "gris",
                ((r.get("indicators") or {}).get("exhibicion") or {}).get("color") or "gris",
                1 if r.get("is_top") else 0,
                r.get("performance_label") or "Sin clasificar",
                r.get("rotation_label") or "Normal",
                r.get("coverage_months"),
                float(r.get("suggested_order_qty") or 0.0),
                float(r.get("suggested_discount_pct") or 0.0),
                float(r.get("available_today") or 0.0),
                float(r.get("incoming_qty") or 0.0),
                float(r.get("total_to_sell") or 0.0),
                1 if r.get("has_overdue_po") else 0,
                1 if r.get("has_overdue_90") else 0,
                1 if r.get("out_of_budget") else 0,
                len(r.get("alerts") or []),
                len(r.get("uncertified_fields") or []),
                _compact_row_for_db(r),
                pid,
            )
            for pid, r in updated_rows.items()
        ],
    )

    # Actualizar categorías afectadas en `budget_cache`
    updated_budgets: Dict[str, Dict[str, Any]] = {}
    for cat in affected_cats:
        brow = conn.execute("SELECT data_json FROM budget_cache WHERE category = ?", (cat,)).fetchone()
        if not brow:
            continue
        bcat = json.loads(brow["data_json"])
        cat_amber_pct = float(params("semaphore_budget_amber_pct", category=cat))
        delta = cat_order_cost_delta.get(cat, 0.0)
        new_cur_cost = round(max(0.0, float(bcat.get("current_order_cost") or 0.0) + delta), 2)
        committed = float(bcat.get("committed") or 0.0)
        gross_cap = float(bcat.get("gross_cap") or 0.0)
        avail = float(bcat.get("available") or 0.0)
        used_cost = round(committed + new_cur_cost, 2)
        used_pct = round((used_cost / gross_cap * 100.0), 1) if gross_cap > 0 else (100.0 if used_cost > 0 or avail < 0 else 0.0)
        rem_after = round(avail - new_cur_cost, 2)

        if avail < 0 or rem_after < 0 or used_pct > 100.0:
            sem = {"color": "rojo", "label": "Excedido", "icon": "error", "action": "Ver lista de liberación"}
        elif used_pct >= cat_amber_pct:
            sem = {"color": "ámbar", "label": f"{used_pct:.0f}% usado", "icon": "warning", "action": None}
        else:
            sem = {"color": "verde", "label": f"{used_pct:.0f}% usado", "icon": "check_circle", "action": None}

        bcat["current_order_cost"] = new_cur_cost
        bcat["used_cost"] = used_cost
        bcat["used_pct"] = used_pct
        bcat["remaining_after_order"] = rem_after
        bcat["semaphore"] = sem
        updated_budgets[cat] = bcat
        conn.execute(
            "UPDATE budget_cache SET computed_at = ?, data_json = ? WHERE category = ?",
            (now, json.dumps(bcat, ensure_ascii=False, separators=(",", ":")), cat),
        )
    conn.commit()

    # Actualizar cachés en RAM sin mutación in-place e invalidar bundle completo para no dejar resúmenes desactualizados
    db_key = _conn_db_key(conn)
    _bump_local_rev(db_key)
    new_sig = _fast_cache_signature(conn)

    with _CACHE_LOCK:
        pc = _PANEL_MEM_CACHE.get(db_key)
        if pc:
            new_rows_list = [
                strip_row_for_table(updated_rows[r["id"]]) if r["id"] in updated_rows else r
                for r in pc[1]
            ]
            _PANEL_MEM_CACHE[db_key] = (new_sig, new_rows_list)

        bc = _BUDGET_MEM_CACHE.get(db_key)
        if bc:
            _BUDGET_MEM_CACHE[db_key] = (new_sig, {**bc[1], **updated_budgets})

        _BUNDLE_MEM_CACHE.pop(db_key, None)

    if schedule_full_bg and db_key != ":memory:":
        schedule_background_recompute(db_key)

    return {
        "updated_ids": list(updated_rows.keys()),
        "categories_updated": sorted(affected_cats),
        "mode": "incremental",
    }


def preview_parameter_change(
    conn: sqlite3.Connection,
    key: str,
    new_value: Any,
    *,
    scope_type: str = "global",
    scope_value: str = "*",
) -> Dict[str, Any]:
    """Calcula en memoria cuántos productos y presupuestos cambiarían al modificar un parámetro.

    No guarda ningún cambio en la base de datos.
    """
    base_param = conn.execute(
        "SELECT value_text, value_type, label FROM parameters WHERE param_key = ? AND scope_type = 'global'",
        (key,),
    ).fetchone()
    if not base_param:
        raise ValueError(f"Parámetro desconocido: {key}")

    vtype = base_param["value_type"]
    parsed_new = (
        new_value
        if (vtype == "json" and isinstance(new_value, (list, dict)))
        else parse_param_value(str(new_value), vtype)
    )

    scoped_existing = conn.execute(
        "SELECT value_text FROM parameters WHERE param_key = ? AND scope_type = ? AND scope_value = ?",
        (key, scope_type, scope_value),
    ).fetchone()
    old_val = parse_param_value(
        scoped_existing["value_text"] if scoped_existing else base_param["value_text"],
        vtype,
    )

    before = recompute_all(conn, write_cache=False, include_heavy_detail=False)
    after = recompute_all(
        conn,
        write_cache=False,
        include_heavy_detail=False,
        param_overrides={
            key: {
                "__scoped__": True,
                "scope_type": scope_type,
                "scope_value": scope_value,
                "value": parsed_new,
            }
        },
    )

    order_changed = 0
    discount_changed = 0
    semaphore_changed = 0
    sample_changes: List[Dict[str, Any]] = []

    for pid, b_row in before["panel_by_product"].items():
        a_row = after["panel_by_product"][pid]
        ord_diff = a_row["suggested_order_qty"] - b_row["suggested_order_qty"]
        disc_diff = a_row["suggested_discount_pct"] - b_row["suggested_discount_pct"]
        sem_diff = a_row["semaphore"]["color"] != b_row["semaphore"]["color"]

        if ord_diff != 0:
            order_changed += 1
        if abs(disc_diff) >= 0.01:
            discount_changed += 1
        if sem_diff:
            semaphore_changed += 1

        if (ord_diff != 0 or abs(disc_diff) >= 0.01 or sem_diff) and len(sample_changes) < 15:
            sample_changes.append({
                "product_id": pid,
                "sku": b_row["sku"],
                "name": b_row["name"],
                "category": b_row["category"],
                "old_order_qty": b_row["suggested_order_qty"],
                "new_order_qty": a_row["suggested_order_qty"],
                "old_discount_pct": b_row["suggested_discount_pct"],
                "new_discount_pct": a_row["suggested_discount_pct"],
                "old_semaphore": b_row["semaphore"]["color"],
                "new_semaphore": a_row["semaphore"]["color"],
            })

    budget_deltas = {}
    for cat, b_cat in before["budgets"]["categories"].items():
        a_cat = after["budgets"]["categories"][cat]
        delta = round(a_cat["available"] - b_cat["available"], 2)
        if abs(delta) >= 0.01:
            budget_deltas[cat] = {
                "old_available": b_cat["available"],
                "new_available": a_cat["available"],
                "delta": delta,
            }

    return {
        "param_key": key,
        "label": base_param["label"],
        "scope_type": scope_type,
        "scope_value": scope_value,
        "old_value": old_val,
        "new_value": parsed_new,
        "products_order_changed": order_changed,
        "products_discount_changed": discount_changed,
        "products_semaphore_changed": semaphore_changed,
        "total_products_impacted": len(
            {
                pid
                for pid, b_row in before["panel_by_product"].items()
                if (
                    after["panel_by_product"][pid]["suggested_order_qty"] != b_row["suggested_order_qty"]
                    or abs(after["panel_by_product"][pid]["suggested_discount_pct"] - b_row["suggested_discount_pct"]) >= 0.01
                    or after["panel_by_product"][pid]["semaphore"]["color"] != b_row["semaphore"]["color"]
                )
            }
        ),
        "budget_delta_by_category": budget_deltas,
        "sample_changes": sample_changes,
    }
