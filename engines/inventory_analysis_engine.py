"""Motor local de Análisis de inventario unificado con DOC 5 (Complemento del 28 de diciembre de 2026:
redistribución, display protegido, kit de camas y descuentos automáticos, sin conexión externa).

Manda DOC 5 sobre Complemento 15 dic Sec. 4, 6 y 8 y sobre Complemento 22 dic Sec. 5.8:
- Métricas ajustadas por disponibilidad real (`months_available = clamp(days / 30.44, 1, 12)`,
  `adjusted_monthly_sales = clean_units_12m / months_available`, `is_new = days < 60`), eliminando `/ 12` fijo.
- Display protegido (`protected_display`) y tablero de kit de camas (`bed_kit_board`): excluye piezas
  protegidas de cobertura, descuentos y lentos en tienda; lámparas colgantes en tienda = display fijo
  (en CEDIS sí se evalúan); reposición CEDIS -> excedente otra tienda -> compra.
- Cascada de 14 pasos de descuentos sugeridos (`doc5_discounts`): múltiplos de 5, tope 60%, sin piso
  de margen (`below_cost=True`), `EXMAE` tope 35% solo en cobertura (pasos 11-13), `TOP` 0% con alerta
  si cobertura > 8m, `NEW` (<60d) en evaluación 0%, ciclos progresivos por familia (`60d` accesorios
  20%->30%, `90d` decoración 30%->50%, `120d` muebles 30%->50%, +5pp/14d tras 50d de espera y sugerencia
  de outlet tras 14d en 50%), reemplazando los plazos fijos de 100d y escalones 40/45/50%.
- Plan de redistribución (`doc5_redistribution`): lentos por familia, almacén sin exhibir (tienda ideal 24m
  con Casa Creata al 70% de Puerto Cancún), emparejamiento entra/sale (recién llegados -> mayor valor,
  nunca entra modelo saliente) y órdenes sin coherencia (`years_covered = open_po_qty / (adjusted_monthly_sales * 12)`),
  conservando desarme/completado de sets, apuestas vigentes, cooldowns 90d/60d e inspección en 2 momentos.
- Validación trimestral de plazos (`quarterly_threshold_validation`): 100% solo lectura sobre entradas > 240d.
- Cero carga de PII de clientes.
"""

from __future__ import annotations

import functools
import json
import re
import sqlite3
import statistics
import unicodedata
from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from db import now_iso, rows_to_dicts
from engines import (
    compute_margin_pct,
    get_as_of_date,
    is_store_warehouse_reliable,
    load_param_resolver,
    parse_date,
    round_discount_to_multiple_of_5,
)
from engines.category_engine import resolve_product_category
from engines.doc5_redistribution_engine import (
    DOC5_OUT_OF_ANALYSIS_CREATA_CATS,
    broad_category_doc5,
    classify_doc5_product_family,
    compute_adjusted_sales_metrics,
    compute_doc5_discount_suggestions,
    compute_doc5_redistribution_plan,
    compute_doc5_slow_cycle_discount,
    compute_protected_display_and_kit,
    compute_quarterly_threshold_validation,
    get_doc5_family_thresholds,
    load_doc5_context,
)
from engines.exhibition_engine import compute_allowed_stores
from services.github_photos import get_photo_index

EXCLUDED_LOCATION_TYPES = frozenset({
    "reparaciones",
    "garantias",
    "incompletos",
    "mermas",
    "consignas",
    "cedis_revision",
})

CEDIS_DELIVERY_CATEGORIES = frozenset({"salas", "comedores", "recamaras"})

WINNERS_BROAD_CATEGORIES = frozenset({
    "Salas",
    "Comedores",
    "Recámaras",
    "Mesas de sala",
    "Auxiliares",
    "Exterior",
})

OUT_OF_ANALYSIS_CATEGORIES = frozenset({
    "telas",
    "tela",
    "mueble especial proyecto",
    "productos bodega",
    "persianas y cortinas",
    "revestimientos de pared",
    "pisos",
    "servicios",
    "servicio",
})

OUT_OF_ANALYSIS_KEYWORDS = (
    "tela ",
    " telas",
    "insumo",
    "tapiceria",
    "proyecto",
    "display",
    "muestrario",
    "exhibidor",
    "por metro",
    "metro lineal",
)

DISCONTINUED_STATUSES = frozenset({"Baja", "Descontinuado", "Rezagado", "Outlet", "Sustituto"})
EXCLUDED_PEAK_CLASSES = frozenset({"Proyecto", "Atípico", "Sin clasificar"})

INSPECTION_CHECKLIST_KEYS: Tuple[Tuple[str, str], ...] = (
    ("estructura", "Estructura"),
    ("tela_tapiz", "Tela o tapiz"),
    ("manchas", "Sin manchas"),
    ("rayones", "Sin rayones"),
    ("patas", "Patas"),
    ("herrajes", "Herrajes"),
    ("cojines", "Cojines"),
    ("piezas_completas", "Piezas completas"),
)


@functools.lru_cache(maxsize=4096)
def _norm_str(raw_str: str) -> str:
    nfd = unicodedata.normalize("NFD", raw_str.strip().lower())
    return "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")


def _norm(text: Any) -> str:
    if not text:
        return ""
    return _norm_str(str(text))


def _broad_category(category: Any) -> str:
    if not category:
        return "Accesorios decorativos"
    return broad_category_doc5(str(category))


def _furniture_type(product: Dict[str, Any]) -> str:
    txt = f"{_norm(product.get('name'))} {_norm(product.get('catalog_subcategory'))}"
    if any(k in txt for k in ("cama", "cabecera", "base cama", "colchon")):
        return "cama"
    if any(k in txt for k in ("buro", "comoda", "cajonera", "tocador")):
        return "buró o cómoda"
    if any(k in txt for k in ("silla", "banco", "taburete", "banqueta")):
        return "silla o banco"
    if any(k in txt for k in ("bufetera", "credenza", "librero", "consola", "vitrina", "mueble tv", "tv stand", "gabinete", "aparador")):
        return "guardado"
    if "mesa" in txt:
        return "mesa"
    if any(k in txt for k in ("sala", "sofa", "sillon", "love", "loveseat", "chaise", "esquinero", "ottoman", "modular", "reclinable")):
        return "sala"
    return "otro"


def _extract_fabric_token(product: Dict[str, Any]) -> str:
    name = _norm(product.get("name"))
    model = _norm(product.get("model_name"))
    cleaned = name.replace(model, " ") if model else name
    for piece_word in (
        "sillon", "derecho", "izquierdo", "sin brazos", "esquinero", "ottoman",
        "chaise", "longue", "love", "loveseat", "seat", "modulo", "modular",
        "brazo", "brazos", "sala", "sofa", "con", "de", "en", "tela", "tapiz",
        "1p", "2p", "3p", "izq", "der", "esq",
    ):
        cleaned = re.sub(rf"\b{re.escape(piece_word)}\b", " ", cleaned)
    tokens = [t for t in re.split(r"[^a-z0-9]+", cleaned) if len(t) >= 3]
    return " ".join(tokens[:3]) if tokens else "estandar"


def _is_out_of_analysis(product: Dict[str, Any], has_decimal_qty: bool, creata_cat: str) -> Tuple[bool, str]:
    explicit = product.get("exhibited_and_sold_in_store")
    if explicit is not None:
        if int(explicit) == 0:
            return True, "Marcado como no exhibible/vendible en tienda"
        return False, ""
    if creata_cat in DOC5_OUT_OF_ANALYSIS_CREATA_CATS:
        return True, f"Categoría {creata_cat} fuera del análisis operativo"
    if has_decimal_qty:
        return True, "Vendido por metro o con piezas decimales"
    cat_n = _norm(product.get("category"))
    if cat_n in OUT_OF_ANALYSIS_CATEGORIES:
        return True, f"Categoría fuera del análisis ({product.get('category')})"
    combined = f" {_norm(product.get('name'))}  {_norm(product.get('catalog_subcategory'))} "
    for kw in OUT_OF_ANALYSIS_KEYWORDS:
        if kw in combined:
            return True, f"Identificado fuera del análisis ('{kw.strip()}')"
    return False, ""


def _semaphore_delta(current: float, previous: Optional[float], *, lower_is_better: bool = True) -> Dict[str, Any]:
    if previous is None:
        return {"delta": None, "delta_pct": None, "trend": "sin_referencia"}
    delta = round(current - previous, 2)
    delta_pct = round((delta / previous) * 100.0, 1) if previous > 0 else (100.0 if delta > 0 else 0.0)
    if abs(delta) < 1e-6:
        trend = "estable"
    elif (delta < 0 and lower_is_better) or (delta > 0 and not lower_is_better):
        trend = "mejora"
    else:
        trend = "empeora"
    return {"delta": delta, "delta_pct": delta_pct, "trend": trend}


def _fmt_mxn(val: float) -> str:
    if abs(val) >= 1_000_000:
        return f"${val / 1_000_000:.1f} M"
    return f"${val:,.0f}"


def _json_safe_keys(obj: Any) -> Any:
    """Convierte claves de diccionarios (tuplas o enteros) a `str` para serialización JSON determinista."""
    if isinstance(obj, dict):
        return {
            (f"{k[0]}:{k[1]}" if isinstance(k, tuple) and len(k) == 2 else str(k)): _json_safe_keys(v)
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_json_safe_keys(x) for x in obj]
    if isinstance(obj, tuple):
        return [_json_safe_keys(x) for x in obj]
    return obj


def compute_inventory_analysis(
    conn: sqlite3.Connection,
    *,
    as_of: Optional[date] = None,
    param_overrides: Optional[Dict[str, Any]] = None,
    is_rotation_cut: bool = False,
    store_filter: Optional[int] = None,
    category_filter: Optional[str] = None,
    supplier_filter: Optional[int] = None,
    llm_callable: Optional[Callable[[Dict[str, Any]], str]] = None,
) -> Dict[str, Any]:
    """Ejecuta el análisis completo de inventario unificado con DOC 5 (100% local, solo lectura y determinista)."""
    as_of = as_of or get_as_of_date(conn)
    params = load_param_resolver(conn, overrides=param_overrides)

    # Parámetros DOC 5 + configuración operativa de análisis
    new_product_days = int(params("doc5_new_product_days", default=60) or 60)
    slow_days_acc = int(params("doc5_slow_days_accessories", default=60) or 60)
    slow_days_acc_s2 = int(params("doc5_slow_days_accessories_step2", default=90) or 90)
    slow_days_decor = int(params("doc5_slow_days_decor", default=90) or 90)
    slow_days_furn = int(params("doc5_slow_days_furniture", default=120) or 120)
    cycle_wait_days = int(params("doc5_cycle_wait_days", default=50) or 50)
    cycle_step_pp = float(params("doc5_cycle_step_pp", default=5.0) or 5.0)
    cycle_step_days = int(params("doc5_cycle_step_days", default=14) or 14)
    cycle_max_pct = float(params("doc5_cycle_max_pct", default=50.0) or 50.0)
    outlet_wait_days = int(params("doc5_outlet_wait_days_at_max", default=14) or 14)
    liquidation_pct = float(params("doc5_liquidation_pct", default=55.0) or 55.0)
    max_disc_cap = float(params("doc5_global_cap_pct", default=60.0) or 60.0)
    exmae_cov_cap = float(params("doc5_exmae_cov_cap_pct", default=35.0) or 35.0)
    cov_30 = float(params("doc5_cov_tier1_months", default=4.0) or 4.0)
    cov_35 = float(params("doc5_cov_tier2_months", default=8.0) or 8.0)
    cov_40 = float(params("doc5_cov_tier3_months", default=12.0) or 12.0)
    cov_p1 = float(params("doc5_cov_tier1_pct", default=30.0) or 30.0)
    cov_p2 = float(params("doc5_cov_tier2_pct", default=35.0) or 35.0)
    cov_p3 = float(params("doc5_cov_tier3_pct", default=40.0) or 40.0)
    top_excess_cov = float(params("doc5_top_excess_cov_months", default=8.0) or 8.0)
    move_min_sales_12m = int(params("doc5_move_min_other_store_units_12m", default=3) or 3)
    return_cedis_min_annual = int(params("doc5_return_cedis_min_annual_units", default=6) or 6)
    incoherent_po_cov_months = float(params("doc5_incoherent_po_months", default=12.0) or 12.0)
    casa_ref_share = float(params("doc5_casa_creata_ref_share", default=0.70) or 0.70)
    model_sample_enabled = int(params("doc5_model_sample_enabled", default=0) or 0) == 1
    min_exh_piece_enabled = int(params("doc5_min_exhibition_piece_enabled", default=0) or 0) == 1

    new_store_days = int(params("inv_analysis_new_store_days", default=100) or 100)
    new_store_ref_months = int(params("inv_analysis_new_store_ref_months", default=12) or 12)
    rotates_no_display_cov = float(params("inv_analysis_rotates_no_display_cov_months", default=4.0) or 4.0)
    winners_top_n = int(params("inv_analysis_winners_top_n", default=60) or 60)
    winner_missing_min_sales = int(params("inv_analysis_winner_missing_min_sales", default=6) or 6)
    winner_slow_min_model_sales = int(params("inv_analysis_winner_slow_min_model_sales", default=20) or 20)
    winner_slow_max_share_pct = float(params("inv_analysis_winner_slow_max_share_pct", default=10.0) or 10.0)
    no_disc_min_sales = int(params("inv_analysis_no_discount_min_sales_12m", default=6) or 6)
    no_disc_max_cov = float(params("inv_analysis_no_discount_max_cov_months", default=2.0) or 2.0)
    min_price_cost_ratio = float(params("inv_analysis_min_price_cost_ratio", default=1.2) or 1.2)
    disc_step = int(params("inv_analysis_discount_multiple", default=5) or 5)

    # Ejecutar motor DOC 5 compartiendo una sola carga de contexto (0 datos de clientes)
    doc5_ctx = load_doc5_context(conn, params=params, as_of=as_of)
    prot_bundle = compute_protected_display_and_kit(conn, context=doc5_ctx)
    disc_bundle = compute_doc5_discount_suggestions(conn, context=doc5_ctx, protected_display=prot_bundle)
    red_bundle = compute_doc5_redistribution_plan(
        conn, context=doc5_ctx, protected_display=prot_bundle, discounts=disc_bundle
    )
    qval_bundle = compute_quarterly_threshold_validation(conn, context=doc5_ctx)

    prot_by_ps: Dict[Tuple[int, int], float] = prot_bundle["protected_qty_by_prod_store"]
    prot_by_p: Dict[int, float] = prot_bundle["protected_qty_by_prod"]

    stores = rows_to_dicts(conn.execute("SELECT * FROM stores WHERE active = 1 ORDER BY id").fetchall())
    stores_by_id = {int(s["id"]): s for s in stores}
    store_ids_ordered = [int(s["id"]) for s in stores]
    store_wh_reliable: Dict[int, bool] = {
        int(s["id"]): is_store_warehouse_reliable(params, s.get("code")) for s in stores
    }

    locations = rows_to_dicts(conn.execute("SELECT * FROM locations WHERE active = 1 ORDER BY id").fetchall())
    locs_by_id = {int(l["id"]): l for l in locations}
    suppliers = {int(s["id"]): s for s in rows_to_dicts(conn.execute("SELECT * FROM suppliers").fetchall())}
    products = rows_to_dicts(conn.execute("SELECT * FROM products WHERE archived = 0 ORDER BY id").fetchall())
    products_by_id = {int(p["id"]): p for p in products}

    exceptions = rows_to_dicts(conn.execute("SELECT * FROM product_store_exceptions WHERE active = 1").fetchall())
    exc_by_prod: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for ex in exceptions:
        exc_by_prod[int(ex["product_id"])].append(ex)

    photos_disabled = bool(get_photo_index().get_status().get("disabled", True))
    top_product_ids: Set[int] = set()
    photo_by_prod: Dict[int, Tuple[Optional[str], Optional[str]]] = {}
    try:
        for pc in conn.execute(
            """
            SELECT product_id, is_top,
                   json_extract(metrics_json, '$.photo_product_url') AS ppu,
                   json_extract(metrics_json, '$.photo_finish_url') AS pfu
            FROM panel_cache
            """
        ).fetchall():
            pid_c = int(pc["product_id"])
            if int(pc["is_top"] or 0) == 1:
                top_product_ids.add(pid_c)
            if not photos_disabled and (pc["ppu"] or pc["pfu"]):
                photo_by_prod[pid_c] = (pc["ppu"], pc["pfu"])
    except sqlite3.OperationalError:
        pass
    for p in products:
        if p.get("is_top_manual") or resolve_product_category(p) == "TOP":
            top_product_ids.add(int(p["id"]))

    first_sale_by_store: Dict[int, str] = {}
    for sr in conn.execute(
        "SELECT store_id, MIN(sale_date) AS fd FROM sales_history WHERE store_id IS NOT NULL GROUP BY store_id"
    ).fetchall():
        if sr["fd"]:
            first_sale_by_store[int(sr["store_id"])] = str(sr["fd"])

    store_age_days: Dict[int, int] = {}
    store_ref_id: Dict[int, Optional[int]] = {}
    pc_default_id = next(
        (int(s["id"]) for s in stores if str(s.get("code") or "").upper() == "PC"),
        store_ids_ordered[0] if store_ids_ordered else None,
    )
    for s in stores:
        sid = int(s["id"])
        opened_dt = parse_date(s.get("opened_date")) or parse_date(first_sale_by_store.get(sid))
        store_age_days[sid] = max(0, (as_of - opened_dt).days) if opened_dt else 731
        ref_id = s.get("reference_store_id")
        is_cc = str(s.get("code") or "").upper() == "CC"
        if ref_id is None and (store_age_days[sid] < new_store_ref_months * 30 or is_cc) and pc_default_id and pc_default_id != sid:
            ref_id = pc_default_id
        store_ref_id[sid] = int(ref_id) if ref_id is not None else None

    inv_rows = rows_to_dicts(conn.execute("SELECT * FROM inventory_balances").fetchall())

    # Capas / renglones de costo por ubicación (`inventory_lots`) con respaldo a `products.cost`
    lot_cost_by_prod_loc: Dict[Tuple[int, int], Tuple[float, float]] = {}
    has_any_lots = False
    try:
        for lr in conn.execute(
            """
            SELECT product_id, location_id,
                   SUM(qty) AS qty_sum,
                   SUM(CASE WHEN line_total_cost > 0 THEN line_total_cost ELSE qty * unit_cost END) AS cost_sum
            FROM inventory_lots
            WHERE qty > 0
            GROUP BY product_id, location_id
            """
        ).fetchall():
            has_any_lots = True
            lot_cost_by_prod_loc[(int(lr["product_id"]), int(lr["location_id"]))] = (
                float(lr["qty_sum"] or 0.0),
                float(lr["cost_sum"] or 0.0),
            )
    except sqlite3.OperationalError:
        pass

    decimal_qty_prods: Set[int] = set()
    store_qty_by_prod: Dict[int, Dict[int, float]] = defaultdict(lambda: defaultdict(float))
    store_wh_reliable_by_prod: Dict[int, Dict[int, float]] = defaultdict(lambda: defaultdict(float))
    cedis_qty_by_prod: Dict[int, float] = defaultdict(float)
    outlet_qty_by_prod: Dict[int, float] = defaultdict(float)
    rezagados_qty_by_prod: Dict[int, float] = defaultdict(float)
    cedis_revision_qty_by_prod: Dict[int, float] = defaultdict(float)

    cedis_cost_by_prod: Dict[int, float] = defaultdict(float)
    store_cost_by_prod: Dict[int, Dict[int, float]] = defaultdict(lambda: defaultdict(float))
    outlet_cost_by_prod: Dict[int, float] = defaultdict(float)
    rezagados_cost_by_prod: Dict[int, float] = defaultdict(float)
    lot_valued_count = 0
    master_valued_count = 0

    def _line_cost(pid: int, lid: int, avail_qty: float, phys_qty: float) -> float:
        nonlocal lot_valued_count, master_valued_count
        if avail_qty <= 0:
            return 0.0
        lot = lot_cost_by_prod_loc.get((pid, lid))
        if lot and lot[0] > 0:
            lot_valued_count += 1
            ratio = min(1.0, avail_qty / lot[0]) if phys_qty > 0 else 1.0
            return lot[1] * ratio
        master_valued_count += 1
        return avail_qty * float(products_by_id[pid].get("cost") or 0.0)

    for inv in inv_rows:
        pid = int(inv["product_id"])
        if pid not in products_by_id:
            continue
        lid = int(inv["location_id"])
        loc = locs_by_id.get(lid)
        if not loc:
            continue
        phys = float(inv["qty_physical"] or 0.0)
        resv = float(inv["qty_reserved"] or 0.0)
        if phys > 0 and abs(phys - round(phys)) > 1e-3:
            decimal_qty_prods.add(pid)
        avail = max(0.0, phys - resv)
        if avail <= 0:
            continue

        ltype = loc["location_type"]
        if ltype == "cedis_revision":
            cedis_revision_qty_by_prod[pid] += avail
            continue
        if ltype in EXCLUDED_LOCATION_TYPES:
            continue

        lc = _line_cost(pid, lid, avail, phys)
        if ltype == "cedis":
            cedis_qty_by_prod[pid] += avail
            cedis_cost_by_prod[pid] += lc
        elif ltype == "outlet":
            outlet_qty_by_prod[pid] += avail
            outlet_cost_by_prod[pid] += lc
        elif ltype == "rezagados":
            rezagados_qty_by_prod[pid] += avail
            rezagados_cost_by_prod[pid] += lc
        elif ltype == "store_floor" and loc.get("store_id"):
            sid = int(loc["store_id"])
            store_qty_by_prod[pid][sid] += avail
            store_cost_by_prod[pid][sid] += lc
        elif ltype == "store_warehouse" and loc.get("store_id"):
            sid = int(loc["store_id"])
            if store_wh_reliable.get(sid, False):
                store_wh_reliable_by_prod[pid][sid] += avail
                store_cost_by_prod[pid][sid] += lc
            else:
                store_qty_by_prod[pid][sid] += avail
                store_cost_by_prod[pid][sid] += lc

    if has_any_lots and lot_valued_count > 0 and master_valued_count == 0:
        valuation_mode = "por_renglon"
    elif has_any_lots and lot_valued_count > 0:
        valuation_mode = "mixto"
    else:
        valuation_mode = "costo_clave"

    # Órdenes abiertas sin cliente asignado + apuestas vigentes
    po_bets_active: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    po_bets_by_po: Dict[int, Dict[str, Any]] = {}
    try:
        for br in rows_to_dicts(
            conn.execute(
                "SELECT * FROM purchase_order_bets WHERE active = 1 AND review_date >= ?",
                (as_of.isoformat(),),
            ).fetchall()
        ):
            po_bets_active[int(br["product_id"])].append(br)
            if br.get("po_id") is not None:
                po_bets_by_po[int(br["po_id"])] = br
    except sqlite3.OperationalError:
        pass

    open_po_lines = rows_to_dicts(
        conn.execute(
            """
            SELECT pol.id AS po_line_id, pol.po_id, pol.product_id, pol.qty_ordered, pol.qty_received,
                   pol.unit_cost, pol.is_for_customer_order AS pol_cust,
                   po.po_number, po.supplier_id, po.order_date, po.current_promised_date,
                   po.is_for_customer_order AS po_cust, s.name AS supplier_name
            FROM purchase_order_lines pol
            JOIN purchase_orders po ON po.id = pol.po_id
            LEFT JOIN suppliers s ON s.id = po.supplier_id
            WHERE po.status IN ('draft', 'open', 'partial')
              AND pol.line_status IN ('open', 'partial')
            ORDER BY po.current_promised_date ASC, pol.id ASC
            """
        ).fetchall()
    )

    incoming_qty_by_prod: Dict[int, float] = defaultdict(float)
    incoming_cost_by_prod: Dict[int, float] = defaultdict(float)
    incoming_lines_by_prod: Dict[int, List[Dict[str, Any]]] = defaultdict(list)

    for pol in open_po_lines:
        pid = int(pol["product_id"])
        if pid not in products_by_id:
            continue
        if bool(pol["po_cust"]) or bool(pol["pol_cust"]):
            continue
        rem = max(0.0, float(pol["qty_ordered"] or 0.0) - float(pol["qty_received"] or 0.0))
        if rem <= 0:
            continue
        ucost = float(pol["unit_cost"] or products_by_id[pid].get("cost") or 0.0)
        incoming_qty_by_prod[pid] += rem
        incoming_cost_by_prod[pid] += rem * ucost
        incoming_lines_by_prod[pid].append({
            "po_id": int(pol["po_id"]),
            "po_line_id": int(pol["po_line_id"]),
            "po_number": pol["po_number"],
            "supplier_id": pol["supplier_id"],
            "supplier_name": pol["supplier_name"] or "",
            "qty_pending": int(round(rem)),
            "unit_cost": round(ucost, 2),
            "pending_cost": round(rem * ucost, 2),
            "order_date": pol["order_date"],
            "promised_date": pol["current_promised_date"],
            "is_bet": int(pol["po_id"]) in po_bets_by_po,
        })

    # Ventas limpias en tiendas + Outlet Colosio (CERO columnas PII de clientes)
    d_24m = (as_of - timedelta(days=730)).isoformat()
    d_12m = (as_of - timedelta(days=365)).isoformat()
    d_90d = (as_of - timedelta(days=90)).isoformat()

    peak_class_by_id = {
        int(pk["id"]): str(pk["classification"] or "")
        for pk in conn.execute("SELECT id, classification FROM sales_peaks").fetchall()
    }

    sales_12m_total: Dict[int, float] = defaultdict(float)
    sales_24m_total: Dict[int, float] = defaultdict(float)
    sales_12m_by_store: Dict[int, Dict[int, float]] = defaultdict(lambda: defaultdict(float))
    sales_24m_by_store: Dict[int, Dict[int, float]] = defaultdict(lambda: defaultdict(float))
    first_sale_any: Dict[int, str] = {}
    last_sale_any: Dict[int, str] = {}
    last_sale_by_store: Dict[int, Dict[int, str]] = defaultdict(dict)
    disc_90d_samples: Dict[int, List[float]] = defaultdict(list)

    for sr in conn.execute(
        """
        SELECT product_id, store_id, branch_name, sale_date, units, discount_pct,
               discount_valid, order_status, is_return, peak_id
        FROM sales_history
        WHERE channel = 'Tienda'
          AND LOWER(COALESCE(order_status, '')) != 'informativo'
          AND sale_date <= ?
        """,
        (as_of.isoformat(),),
    ).fetchall():
        pid = int(sr["product_id"])
        if pid not in products_by_id:
            continue
        pk_id = sr["peak_id"]
        if pk_id is not None and peak_class_by_id.get(int(pk_id)) in EXCLUDED_PEAK_CLASSES:
            continue
        raw_u = float(sr["units"] or 0.0)
        units = -abs(raw_u) if (sr["is_return"] and raw_u > 0) else raw_u
        if units == 0:
            continue
        sid_raw = sr["store_id"]
        is_outlet_sale = (sid_raw is None) and ("outlet" in _norm(sr["branch_name"]))
        if sid_raw is None and not is_outlet_sale:
            continue
        if sid_raw is not None and int(sid_raw) not in stores_by_id:
            continue

        sdate = str(sr["sale_date"])[:10]
        if units > 0:
            if pid not in first_sale_any or sdate < first_sale_any[pid]:
                first_sale_any[pid] = sdate
            if pid not in last_sale_any or sdate > last_sale_any[pid]:
                last_sale_any[pid] = sdate
            if sid_raw is not None:
                sid = int(sid_raw)
                if sid not in last_sale_by_store[pid] or sdate > last_sale_by_store[pid][sid]:
                    last_sale_by_store[pid][sid] = sdate

        if sdate >= d_24m:
            sales_24m_total[pid] += units
            if sid_raw is not None:
                sales_24m_by_store[pid][int(sid_raw)] += units
        if sdate >= d_12m:
            sales_12m_total[pid] += units
            if sid_raw is not None:
                sales_12m_by_store[pid][int(sid_raw)] += units
        if units > 0 and sdate >= d_90d and ((sr["discount_valid"] is None) or int(sr["discount_valid"]) == 1):
            dp = float(sr["discount_pct"] or 0.0)
            if 0.0 <= dp <= 90.0:
                disc_90d_samples[pid].append(dp)

    first_entry_any: Dict[int, str] = dict(doc5_ctx["first_receipt_any"])
    last_entry_by_store: Dict[Tuple[int, int], str] = {}
    for pid_e, st_map_e in doc5_ctx["entry_by_store"].items():
        for sid_e, dt_e in st_map_e.items():
            last_entry_by_store[(int(pid_e), int(sid_e))] = dt_e

    # Cooldowns activos de Sección 14 (90d misma tienda; 60d Almacén sin exhibir)
    cooldown_same_store: Set[Tuple[int, int]] = set(doc5_ctx["cooldown_same_store"])
    cooldown_almacen_60d: Set[int] = set(doc5_ctx["cooldown_almacen_60d"])

    # Sets oficiales + aproximados (modelo + tela en Salas — Sec. 14)
    set_members: Dict[str, List[Tuple[int, int]]] = defaultdict(list)
    set_is_approx: Dict[str, bool] = {}
    seen_sm: Set[Tuple[str, int]] = set()
    for sm in conn.execute("SELECT set_number, product_id, qty_per_set FROM product_set_memberships").fetchall():
        pid_s = int(sm["product_id"])
        sn = str(sm["set_number"] or "").strip()
        if sn and pid_s in products_by_id and (sn, pid_s) not in seen_sm:
            set_members[sn].append((pid_s, max(1, int(sm["qty_per_set"] or 1))))
            set_is_approx[sn] = False
            seen_sm.add((sn, pid_s))
    for p in products:
        sn = str(p.get("set_number") or "").strip()
        pid_s = int(p["id"])
        if sn and (sn, pid_s) not in seen_sm:
            set_members[sn].append((pid_s, max(1, int(p.get("set_qty_per_set") or 1))))
            set_is_approx[sn] = False
            seen_sm.add((sn, pid_s))

    approx_groups: Dict[str, List[int]] = defaultdict(list)
    explicit_set_pids = {pid_s for _, pid_s in seen_sm}
    for p in products:
        pid_s = int(p["id"])
        if pid_s in explicit_set_pids:
            continue
        bc = _broad_category(p.get("category"))
        model_raw = str(p.get("model_name") or "").strip().upper()
        if bc == "Salas" and model_raw and (bool(p.get("is_modular")) or _furniture_type(p) == "sala"):
            approx_groups[f"APPROX::{model_raw}::{_extract_fabric_token(p)}"].append(pid_s)
    for gkey, pids_g in approx_groups.items():
        if len(pids_g) >= 2:
            set_members[gkey] = [(pid_s, 1) for pid_s in sorted(pids_g)]
            set_is_approx[gkey] = True

    prod_to_sets: Dict[int, List[str]] = defaultdict(list)
    for skey, mems in set_members.items():
        if len(mems) >= 2:
            for mpid, _ in mems:
                prod_to_sets[mpid].append(skey)

    # PASO 1 y PASO 2 (DOC 5 Sec. 2 y Sec. 6 — cascada de 14 pasos sin piso de margen ni /12 fijo)
    base_by_prod: Dict[int, Dict[str, Any]] = {}
    out_of_analysis_rows: List[Dict[str, Any]] = []
    where_loc_totals: Dict[str, Dict[str, Any]] = {
        "CEDIS": {"label": "CEDIS", "pieces": 0, "cost_value": 0.0},
        **{
            f"STORE_{s['id']}": {"label": s["name"], "store_id": int(s["id"]), "pieces": 0, "cost_value": 0.0}
            for s in stores
        },
        "OUTLET": {"label": "Outlet Colosio", "pieces": 0, "cost_value": 0.0},
        "REZAGADOS": {"label": "Rezagados", "pieces": 0, "cost_value": 0.0},
    }

    model_sales_24m_by_store: Dict[str, Dict[int, float]] = defaultdict(lambda: defaultdict(float))
    model_sales_12m_by_store: Dict[str, Dict[int, float]] = defaultdict(lambda: defaultdict(float))
    cat_sales_24m_by_store: Dict[str, Dict[int, float]] = defaultdict(lambda: defaultdict(float))

    for p in products:
        pid = int(p["id"])
        model_u = str(p.get("model_name") or "").strip().upper()
        cat_b = _broad_category(p.get("category"))
        for sid, u24 in sales_24m_by_store.get(pid, {}).items():
            if u24 > 0:
                cat_sales_24m_by_store[cat_b][sid] += u24
                if model_u:
                    model_sales_24m_by_store[model_u][sid] += u24
        for sid, u12 in sales_12m_by_store.get(pid, {}).items():
            if u12 > 0 and model_u:
                model_sales_12m_by_store[model_u][sid] += u12

    no_discount_rows: List[Dict[str, Any]] = []
    suggested_discounts_rows: List[Dict[str, Any]] = []

    for p in products:
        pid = int(p["id"])
        cedis_q = cedis_qty_by_prod.get(pid, 0.0)
        outlet_q = outlet_qty_by_prod.get(pid, 0.0)
        rez_q = rezagados_qty_by_prod.get(pid, 0.0)
        st_exh_map = dict(store_qty_by_prod.get(pid, {}))
        st_wh_rel_map = dict(store_wh_reliable_by_prod.get(pid, {}))
        stores_total_q = sum(st_exh_map.values()) + sum(st_wh_rel_map.values())
        total_stock_q = cedis_q + stores_total_q + outlet_q + rez_q
        if total_stock_q <= 0:
            continue

        cedis_c = cedis_cost_by_prod.get(pid, 0.0)
        outlet_c = outlet_cost_by_prod.get(pid, 0.0)
        rez_c = rezagados_cost_by_prod.get(pid, 0.0)
        st_cost_map = dict(store_cost_by_prod.get(pid, {}))
        total_cost_val = cedis_c + sum(st_cost_map.values()) + outlet_c + rez_c

        creata_cat = resolve_product_category(p)
        out_flag, out_reason = _is_out_of_analysis(p, pid in decimal_qty_prods, creata_cat)
        sup = suppliers.get(int(p["supplier_id"])) if p.get("supplier_id") else {}
        sup_name = (sup or {}).get("name", "")
        photos = photo_by_prod.get(pid, (None, None))

        if out_flag:
            out_of_analysis_rows.append({
                "product_id": pid,
                "sku": p["sku"],
                "name": p["name"],
                "category": p["category"],
                "creata_category": creata_cat,
                "supplier_id": p.get("supplier_id"),
                "supplier_name": sup_name,
                "photo_product_url": photos[0],
                "photo_finish_url": photos[1],
                "pieces": round(total_stock_q, 2),
                "cost_value": round(total_cost_val, 2),
                "reason": out_reason,
            })
            continue

        where_loc_totals["CEDIS"]["pieces"] += int(round(cedis_q))
        where_loc_totals["CEDIS"]["cost_value"] += cedis_c
        for sid in store_ids_ordered:
            sq = st_exh_map.get(sid, 0.0) + st_wh_rel_map.get(sid, 0.0)
            where_loc_totals[f"STORE_{sid}"]["pieces"] += int(round(sq))
            where_loc_totals[f"STORE_{sid}"]["cost_value"] += st_cost_map.get(sid, 0.0)
        where_loc_totals["OUTLET"]["pieces"] += int(round(outlet_q))
        where_loc_totals["OUTLET"]["cost_value"] += outlet_c
        where_loc_totals["REZAGADOS"]["pieces"] += int(round(rez_q))
        where_loc_totals["REZAGADOS"]["cost_value"] += rez_c

        first_rec_str = (
            first_entry_any.get(pid)
            or p.get("first_received_date")
            or p.get("first_exhibition_date")
        )
        entry_map_pid = {
            sid_k: last_entry_by_store[(pid, sid_k)]
            for sid_k in st_exh_map
            if (pid, sid_k) in last_entry_by_store
        }
        prot_st_map = {sid_k: float(prot_by_ps.get((pid, sid_k), 0.0)) for sid_k in st_exh_map}
        prot_total = float(prot_by_p.get(pid, 0.0))

        incoming_q = incoming_qty_by_prod.get(pid, 0.0)
        s12 = max(0.0, sales_12m_total.get(pid, 0.0))
        s24 = max(0.0, sales_24m_total.get(pid, 0.0))
        cedis_equiv_q = cedis_q + sum(st_wh_rel_map.values())

        metrics = compute_adjusted_sales_metrics(
            clean_units_12m=s12,
            first_receipt_date=str(first_rec_str)[:10] if first_rec_str else None,
            first_sale_date=first_sale_any.get(pid),
            as_of=as_of,
            params=params,
            last_sale_network_date=last_sale_any.get(pid),
            last_sale_by_store=last_sale_by_store.get(pid),
            entry_date_by_store=entry_map_pid,
            store_qty_by_store=st_exh_map,
            cedis_qty=cedis_equiv_q,
            incoming_qty=incoming_q,
            protected_display_qty=prot_total,
            protected_display_by_store=prot_st_map,
            category=str(p.get("category") or ""),
        )

        age_days = metrics["days_available"]
        days_no_sale_net = metrics["days_no_sale_network"]
        coverage_months = metrics["coverage_months"]
        coverage_raw = metrics["coverage_raw"]
        sellable_qty = metrics["sellable_stock_qty"]
        is_cedis_cat = metrics["is_cedis_only_category"]
        is_new = metrics["is_new"]
        family = classify_doc5_product_family(p.get("category"), p.get("catalog_subcategory"))
        th_fam = get_doc5_family_thresholds(family, params)

        unprot_store_q = sum(max(0.0, q - prot_st_map.get(sid_k, 0.0)) for sid_k, q in st_exh_map.items())
        evaluatable_qty = cedis_equiv_q + unprot_store_q + outlet_q + rez_q
        max_store_days = max(
            (
                metrics["days_no_sale_store"].get(sid_k, 0)
                for sid_k, q in st_exh_map.items()
                if max(0.0, q - prot_st_map.get(sid_k, 0.0)) > 0
            ),
            default=0,
        )

        samples_90 = disc_90d_samples.get(pid) or []
        if samples_90:
            curr_disc_5 = round_discount_to_multiple_of_5(statistics.median(samples_90), step=disc_step, max_cap=max_disc_cap)
        else:
            curr_disc_5 = round_discount_to_multiple_of_5(float(p.get("current_discount_pct") or 0.0), step=disc_step, max_cap=max_disc_cap)

        is_discontinued = (creata_cat == "DESCON") or ((p.get("status") or "") in DISCONTINUED_STATUSES)
        is_top_prod = (creata_cat == "TOP") or (pid in top_product_ids)
        list_price = float(p.get("list_price") or 0.0)
        unit_cost = (total_cost_val / total_stock_q) if total_stock_q > 0 else float(p.get("cost") or 0.0)
        price_review_flag = (list_price <= 0.0) or (unit_cost > 0.0 and list_price < min_price_cost_ratio * unit_cost)

        # CASCADA DE 14 PASOS DOC 5 SEC. 6 (sin piso de margen, EXMAE tope 35% solo en cobertura)
        no_discount_flag = False
        exmae_capped = False
        suggest_outlet = False
        top_excess_alert = False
        sug_disc = 0.0
        rule_step = 14

        if evaluatable_qty <= 0 and prot_total > 0:
            rule_step = 2
            disc_reason = "100% protegido como display (kit de camas o display fijo)"
        elif is_new or (p.get("status") == "Prueba" and age_days < new_product_days):
            rule_step = 3
            disc_reason = f"Nuevo en evaluación ({age_days} días < {new_product_days}d): sin descuento"
        elif is_top_prod:
            rule_step = 4
            if coverage_months is not None and coverage_months > top_excess_cov:
                top_excess_alert = True
                disc_reason = f"TOP sin descuento — ALERTA exceso de cobertura ({coverage_months:.1f}m > {top_excess_cov:.0f}m)"
            else:
                disc_reason = "Producto TOP: excluido de descuento automático"
        elif is_discontinued and s12 <= 0:
            rule_step = 5
            sug_disc = liquidation_pct
            suggest_outlet = True
            disc_reason = f"Descontinuado sin venta en 12 meses: liquidación {int(liquidation_pct)}%"
        elif s24 <= 0 and age_days >= 365:
            rule_step = 6
            sug_disc = liquidation_pct
            suggest_outlet = True
            disc_reason = f"Sin venta en 24 meses ({age_days} días): liquidación {int(liquidation_pct)}%"
        elif s12 <= 0 and days_no_sale_net >= th_fam["slow_days"]:
            rule_step = 7
            cyc = compute_doc5_slow_cycle_discount(days_no_sale_net, family, params, current_discount_pct=curr_disc_5)
            sug_disc = cyc["discount_pct"]
            suggest_outlet = bool(cyc["suggest_outlet"])
            disc_reason = f"Sin venta en 12m ({days_no_sale_net}d, familia {family}): ciclo automático {int(sug_disc)}%" + (
                " — sugerir outlet" if suggest_outlet else ""
            )
        elif is_discontinued:
            rule_step = 8
            rez_dt = parse_date(p.get("rezagado_start_date"))
            days_in_desc = max(0, (as_of - rez_dt).days) if rez_dt else days_no_sale_net
            eff_days = max(th_fam["cycle_entry_days"] + days_in_desc, days_no_sale_net)
            cyc = compute_doc5_slow_cycle_discount(eff_days, family, params, current_discount_pct=curr_disc_5)
            sug_disc = max(30.0, cyc["discount_pct"])
            suggest_outlet = bool(cyc["suggest_outlet"])
            disc_reason = f"DESCON con venta ({int(round(s12))} pzas/12m): ciclo {int(sug_disc)}%" + (
                " — sugerir outlet" if suggest_outlet else ""
            )
        elif max_store_days >= th_fam["slow_days"] and (coverage_months is None or coverage_months > cov_30):
            rule_step = 9
            cyc = compute_doc5_slow_cycle_discount(max_store_days, family, params, current_discount_pct=curr_disc_5)
            sug_disc = cyc["discount_pct"]
            suggest_outlet = bool(cyc["suggest_outlet"])
            disc_reason = f"Lento en tienda ({max_store_days}d sin venta, familia {family}): ciclo {int(sug_disc)}%" + (
                " — sugerir outlet" if suggest_outlet else ""
            )
        elif s12 <= 0:
            rule_step = 10
            disc_reason = f"Sin venta ({days_no_sale_net}d < plazo {th_fam['slow_days']}d de {family}): exhibir antes de descontar"
        elif coverage_months is not None and coverage_months > cov_40:
            rule_step = 11
            sug_disc = cov_p3
            disc_reason = f"Cobertura {coverage_months:.1f} meses (> {cov_40:.0f} meses)"
            if creata_cat == "EXMAE" and not is_rotation_cut and sug_disc > exmae_cov_cap:
                sug_disc = exmae_cov_cap
                exmae_capped = True
                disc_reason += f" — tope EXMAE {int(exmae_cov_cap)}%"
        elif coverage_months is not None and coverage_months > cov_35:
            rule_step = 12
            sug_disc = cov_p2
            disc_reason = f"Cobertura {coverage_months:.1f} meses (> {cov_35:.0f} meses)"
            if creata_cat == "EXMAE" and not is_rotation_cut and sug_disc > exmae_cov_cap:
                sug_disc = exmae_cov_cap
                exmae_capped = True
                disc_reason += f" — tope EXMAE {int(exmae_cov_cap)}%"
        elif coverage_months is not None and coverage_months > cov_30:
            rule_step = 13
            sug_disc = cov_p1
            disc_reason = f"Cobertura {coverage_months:.1f} meses (> {cov_30:.0f} meses)"
            if creata_cat == "EXMAE" and not is_rotation_cut and sug_disc > exmae_cov_cap:
                sug_disc = exmae_cov_cap
                exmae_capped = True
                disc_reason += f" — tope EXMAE {int(exmae_cov_cap)}%"
        elif s12 >= no_disc_min_sales and coverage_months is not None and coverage_months < no_disc_max_cov:
            rule_step = 14
            no_discount_flag = True
            disc_reason = (
                f"No descontar: vendió {int(round(s12))} pzas en 12m ({metrics['adjusted_monthly_sales_1d']}/mes) "
                f"y cobertura {coverage_months:.1f} meses (< {no_disc_max_cov:.0f}m)"
            )
        else:
            rule_step = 14
            disc_reason = f"Rotación sana (cobertura {coverage_months:.1f} meses)" if coverage_months is not None else "Sin sugerencia"

        if sug_disc > 0 and curr_disc_5 > sug_disc:
            sug_disc = curr_disc_5
            disc_reason += f"; conserva mediana 90d ({int(curr_disc_5)}%)"

        sug_disc = round_discount_to_multiple_of_5(min(sug_disc, max_disc_cap), step=disc_step, max_cap=max_disc_cap)

        if price_review_flag:
            disc_price = None
            margin_after = None
            below_cost = False
        else:
            disc_price = round(list_price * (1.0 - sug_disc / 100.0), 2)
            margin_after = round(compute_margin_pct(list_price, sug_disc, unit_cost), 1)
            below_cost = (unit_cost > 0.0) and (disc_price < unit_cost)

        allowed_map = compute_allowed_stores(p, stores, exc_by_prod.get(pid, []), as_of)
        allowed_store_ids = [sid for sid in store_ids_ordered if (allowed_map.get(sid) or {}).get("allowed")]
        if not allowed_store_ids:
            excl_sids = {int(ex["store_id"]) for ex in exc_by_prod.get(pid, []) if ex.get("exception_type") == "exclude"}
            allowed_store_ids = [sid for sid in store_ids_ordered if sid not in excl_sids]

        trial_start = parse_date(p.get("trial_start_date")) or parse_date(metrics["first_availability_date"])
        in_trial_60d = is_new or (
            (p.get("status") == "Prueba" or creata_cat == "NEW")
            and (trial_start is not None)
            and ((as_of - trial_start).days < new_product_days)
        )

        rec = {
            "product_id": pid,
            "sku": p["sku"],
            "name": p["name"],
            "category": p["category"],
            "broad_category": _broad_category(p.get("category")),
            "family": family,
            "family_slow_days": th_fam["slow_days"],
            "furniture_type": _furniture_type(p),
            "model_name": (p.get("model_name") or "").strip(),
            "creata_category": creata_cat,
            "status": p.get("status") or "",
            "supplier_id": p.get("supplier_id"),
            "supplier_name": sup_name,
            "photo_product_url": photos[0],
            "photo_finish_url": photos[1],
            "is_top": is_top_prod,
            "is_new": is_new,
            "is_discontinued": is_discontinued,
            "is_cedis_cat": is_cedis_cat,
            "in_trial_60d": in_trial_60d,
            "cedis_qty": cedis_q,
            "cedis_cost": round(cedis_c, 2),
            "store_qty": st_exh_map,
            "store_cost": st_cost_map,
            "protected_display_qty": prot_total,
            "protected_store_qty": prot_st_map,
            "outlet_qty": outlet_q,
            "rezagados_qty": rez_q,
            "total_stock_qty": total_stock_q,
            "total_cost_value": round(total_cost_val, 2),
            "sellable_qty": sellable_qty,
            "incoming_qty": incoming_q,
            "incoming_cost": round(incoming_cost_by_prod.get(pid, 0.0), 2),
            "sales_12m_total": s12,
            "sales_24m_total": s24,
            "months_available": metrics["months_available"],
            "adjusted_monthly_sales": metrics["adjusted_monthly_sales"],
            "adjusted_monthly_sales_raw": metrics["adjusted_monthly_sales_raw"],
            "annualized_sales": metrics["annualized_sales"],
            "sales_12m_by_store": {sid: max(0.0, sales_12m_by_store.get(pid, {}).get(sid, 0.0)) for sid in store_ids_ordered},
            "sales_24m_by_store": {sid: max(0.0, sales_24m_by_store.get(pid, {}).get(sid, 0.0)) for sid in store_ids_ordered},
            "age_days": age_days,
            "days_no_sale_net": days_no_sale_net,
            "coverage_months": coverage_months,
            "coverage_raw": coverage_raw,
            "list_price": round(list_price, 2),
            "unit_cost": round(unit_cost, 2),
            "current_discount_pct": curr_disc_5,
            "suggested_discount_pct": sug_disc,
            "discount_reason": disc_reason,
            "discount_rule_step": rule_step,
            "discounted_price": disc_price,
            "margin_after_pct": margin_after,
            "below_cost": below_cost,
            "price_review_flag": price_review_flag,
            "price_review_label": "Revisar precio" if price_review_flag else "",
            "maestra_capped": exmae_capped,
            "exmae_capped": exmae_capped,
            "suggest_outlet": suggest_outlet,
            "top_excess_alert": top_excess_alert,
            "no_discount": no_discount_flag,
            "allowed_store_ids": allowed_store_ids,
        }
        base_by_prod[pid] = rec

        if no_discount_flag or is_top_prod:
            no_discount_rows.append({
                "product_id": pid,
                "sku": p["sku"],
                "name": p["name"],
                "category": p["category"],
                "creata_category": creata_cat,
                "supplier_id": p.get("supplier_id"),
                "supplier_name": sup_name,
                "photo_product_url": photos[0],
                "photo_finish_url": photos[1],
                "pieces": int(round(total_stock_q)),
                "sales_12m": int(round(s12)),
                "adjusted_monthly_sales": metrics["adjusted_monthly_sales"],
                "coverage_months": coverage_months,
                "current_discount_pct": curr_disc_5,
                "top_excess_alert": top_excess_alert,
                "reason": disc_reason,
            })

        if sug_disc > 0:
            suggested_discounts_rows.append({
                "product_id": pid,
                "sku": p["sku"],
                "name": p["name"],
                "category": p["category"],
                "creata_category": creata_cat,
                "family": family,
                "status": p.get("status") or "",
                "supplier_id": p.get("supplier_id"),
                "supplier_name": sup_name,
                "photo_product_url": photos[0],
                "photo_finish_url": photos[1],
                "pieces": int(round(total_stock_q)),
                "cost_value": round(total_cost_val, 2),
                "months_available": metrics["months_available"],
                "adjusted_monthly_sales": metrics["adjusted_monthly_sales"],
                "coverage_months": coverage_months,
                "days_no_sale": days_no_sale_net,
                "current_discount_pct": curr_disc_5,
                "suggested_discount_pct": sug_disc,
                "rule_step": rule_step,
                "suggest_outlet": suggest_outlet,
                "exmae_capped": exmae_capped,
                "reason": disc_reason,
                "list_price": round(list_price, 2),
                "discounted_price": disc_price,
                "margin_after_pct": margin_after,
                "below_cost": below_cost,
                "price_review_flag": price_review_flag,
                "price_review_label": "Revisar precio" if price_review_flag else "",
            })

    # PASO 7: Ganadores por tienda
    winner_groups: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for pid, rec in base_by_prod.items():
        if rec["broad_category"] not in WINNERS_BROAD_CATEGORIES or not rec["model_name"]:
            continue
        gkey = (rec["model_name"].upper(), rec["broad_category"])
        wg = winner_groups.get(gkey)
        if wg is None:
            wg = {
                "model_name": rec["model_name"],
                "broad_category": rec["broad_category"],
                "category": rec["category"],
                "product_ids": [],
                "photo_product_url": rec["photo_product_url"],
                "photo_finish_url": rec["photo_finish_url"],
                "supplier_id": rec["supplier_id"],
                "supplier_name": rec["supplier_name"],
                "total_sales_12m": 0.0,
                "cedis_qty": 0.0,
                "incoming_qty": 0.0,
                "by_store_sales": defaultdict(float),
                "by_store_exhibited": defaultdict(float),
            }
            winner_groups[gkey] = wg
        wg["product_ids"].append(pid)
        if not wg["photo_product_url"] and rec["photo_product_url"]:
            wg["photo_product_url"] = rec["photo_product_url"]
        wg["total_sales_12m"] += rec["sales_12m_total"]
        wg["cedis_qty"] += rec["cedis_qty"]
        wg["incoming_qty"] += rec["incoming_qty"]
        for sid in store_ids_ordered:
            wg["by_store_sales"][sid] += rec["sales_12m_by_store"].get(sid, 0.0)
            wg["by_store_exhibited"][sid] += rec["store_qty"].get(sid, 0.0)

    for p in products:
        pid = int(p["id"])
        if pid in base_by_prod:
            continue
        bc = _broad_category(p.get("category"))
        mname = (p.get("model_name") or "").strip()
        if bc not in WINNERS_BROAD_CATEGORIES or not mname:
            continue
        s12_p = max(0.0, sales_12m_total.get(pid, 0.0))
        if s12_p <= 0 and incoming_qty_by_prod.get(pid, 0.0) <= 0:
            continue
        gkey = (mname.upper(), bc)
        wg = winner_groups.get(gkey)
        if wg is None:
            photos = photo_by_prod.get(pid, (None, None))
            sup = suppliers.get(int(p["supplier_id"])) if p.get("supplier_id") else {}
            wg = {
                "model_name": mname,
                "broad_category": bc,
                "category": p["category"],
                "product_ids": [],
                "photo_product_url": photos[0],
                "photo_finish_url": photos[1],
                "supplier_id": p.get("supplier_id"),
                "supplier_name": (sup or {}).get("name", ""),
                "total_sales_12m": 0.0,
                "cedis_qty": 0.0,
                "incoming_qty": 0.0,
                "by_store_sales": defaultdict(float),
                "by_store_exhibited": defaultdict(float),
            }
            winner_groups[gkey] = wg
        wg["product_ids"].append(pid)
        wg["total_sales_12m"] += s12_p
        wg["incoming_qty"] += incoming_qty_by_prod.get(pid, 0.0)
        for sid in store_ids_ordered:
            wg["by_store_sales"][sid] += max(0.0, sales_12m_by_store.get(pid, {}).get(sid, 0.0))

    sorted_winners = sorted(
        winner_groups.values(),
        key=lambda g: (-g["total_sales_12m"], g["model_name"], g["broad_category"]),
    )[:winners_top_n]

    winners_rows: List[Dict[str, Any]] = []
    winner_models_missing_by_store: Dict[int, Set[str]] = defaultdict(set)
    for rank_idx, wg in enumerate(sorted_winners, start=1):
        tot_s = wg["total_sales_12m"]
        no_backup = (wg["cedis_qty"] <= 0) and (wg["incoming_qty"] <= 0)
        per_store_comp: List[Dict[str, Any]] = []
        readings: List[str] = []
        missing_store_names: List[str] = []
        if no_backup:
            readings.append("Sin respaldo")
        best_st_name = None
        best_st_sales = -1
        for sid in store_ids_ordered:
            st_name = stores_by_id[sid]["name"]
            st_s = wg["by_store_sales"].get(sid, 0.0)
            st_e = wg["by_store_exhibited"].get(sid, 0.0)
            st_s_int = int(round(st_s))
            if st_s_int > best_st_sales:
                best_st_sales = st_s_int
                best_st_name = st_name
            share_pct = (st_s / tot_s * 100.0) if tot_s > 0 else 0.0
            st_reading = ""
            if st_s >= winner_missing_min_sales and st_e <= 0:
                st_reading = "Vende y no está exhibido"
                readings.append(f"{st_name}: vende {st_s_int} y no está exhibido")
                missing_store_names.append(st_name)
                winner_models_missing_by_store[sid].add(wg["model_name"].upper())
            elif st_e > 0 and tot_s >= winner_slow_min_model_sales and share_pct < winner_slow_max_share_pct:
                st_reading = "Rota poco"
                readings.append(f"{st_name}: rota poco ({share_pct:.1f}%)")
            per_store_comp.append({
                "store_id": sid,
                "store_code": stores_by_id[sid]["code"],
                "store_name": st_name,
                "sold_12m": st_s_int,
                "exhibited_qty": int(round(st_e)),
                "share_pct": round(share_pct, 1),
                "reading": st_reading,
            })
        prim_pid = sorted(wg["product_ids"])[0] if wg["product_ids"] else None
        winners_rows.append({
            "rank": rank_idx,
            "product_id": prim_pid,
            "sku": f"{len(wg['product_ids'])} clave(s)",
            "name": wg["model_name"],
            "model_name": wg["model_name"],
            "broad_category": wg["broad_category"],
            "category": wg["category"],
            "product_ids": sorted(wg["product_ids"]),
            "primary_product_id": prim_pid,
            "supplier_id": wg["supplier_id"],
            "supplier_name": wg["supplier_name"],
            "photo_product_url": wg["photo_product_url"],
            "photo_finish_url": wg["photo_finish_url"],
            "total_sales_12m": int(round(tot_s)),
            "sales_12m_total": int(round(tot_s)),
            "best_store_name": best_st_name if best_st_sales > 0 else None,
            "best_store_sales_12m": max(0, best_st_sales),
            "missing_stores": missing_store_names,
            "cedis_qty": int(round(wg["cedis_qty"])),
            "incoming_qty": int(round(wg["incoming_qty"])),
            "no_backup": no_backup,
            "comparative_store_sales": per_store_comp,
            "reading": "; ".join(readings) if readings else "Distribución equilibrada",
        })

    # PASO 3 (DOC 5 Sec. 7.1 + Sec. 14 sets): Lentos en tienda por familia (60d/90d/120d), excluyendo display protegido
    model_pieces_in_store: Dict[Tuple[int, str], float] = defaultdict(float)
    for pid, rec in base_by_prod.items():
        mu = rec["model_name"].upper()
        if mu:
            for sid, sq in rec["store_qty"].items():
                if sq > 0:
                    model_pieces_in_store[(sid, mu)] += sq

    raw_store_days: Dict[Tuple[int, int], Tuple[int, bool, Optional[str], float]] = {}
    for pid, rec in base_by_prod.items():
        if rec["in_trial_60d"]:
            continue
        for sid, sq in rec["store_qty"].items():
            if sq <= 0 or store_age_days.get(sid, 0) < new_store_days:
                continue
            prot_q = float(prot_by_ps.get((pid, sid), 0.0))
            unprot_q = max(0.0, sq - prot_q)
            if unprot_q <= 0:
                continue
            if min_exh_piece_enabled and unprot_q <= 1 and rec["sales_12m_total"] >= return_cedis_min_annual:
                continue
            mu = rec["model_name"].upper()
            if model_sample_enabled and mu and model_pieces_in_store.get((sid, mu), 0.0) <= 1 and rec["sales_12m_total"] >= return_cedis_min_annual:
                continue

            ls_str = last_sale_by_store.get(pid, {}).get(sid)
            ls_dt = parse_date(ls_str)
            le_str = last_entry_by_store.get((pid, sid)) or products_by_id[pid].get("first_exhibition_date")
            le_dt = parse_date(le_str)
            missing_entry = le_dt is None
            days_entry = max(0, (as_of - le_dt).days) if le_dt else max(rec["age_days"], 731 if not first_entry_any.get(pid) else rec["age_days"])
            dns = min(max(0, (as_of - ls_dt).days), days_entry) if ls_dt is not None else days_entry
            raw_store_days[(pid, sid)] = (dns, missing_entry, ls_str, unprot_q)

    effective_store_days: Dict[Tuple[int, int], Tuple[int, bool, Optional[str], Optional[str], bool, float]] = {}
    for (pid, sid), (dns, miss, ls_str, unprot_q) in raw_store_days.items():
        eff_dns = dns
        best_skey = None
        best_approx = False
        for skey in prod_to_sets.get(pid, ()):
            mems = set_members.get(skey, [])
            present_days = [raw_store_days[(mpid, sid)][0] for mpid, _ in mems if (mpid, sid) in raw_store_days]
            if len(present_days) >= 2:
                eff_dns = min(eff_dns, min(present_days))
                best_skey = skey
                best_approx = bool(set_is_approx.get(skey, False))
        effective_store_days[(pid, sid)] = (eff_dns, miss, ls_str, best_skey, best_approx, unprot_q)

    incomplete_set_needs: Dict[Tuple[int, str], List[int]] = defaultdict(list)
    for skey, mems in set_members.items():
        if len(mems) < 2:
            continue
        for sid in store_ids_ordered:
            present = [mpid for mpid, qps in mems if base_by_prod.get(mpid, {}).get("store_qty", {}).get(sid, 0.0) >= qps]
            missing = [mpid for mpid, qps in mems if base_by_prod.get(mpid, {}).get("store_qty", {}).get(sid, 0.0) < qps]
            if present and missing:
                for mpid in missing:
                    if base_by_prod.get(mpid, {}).get("cedis_qty", 0.0) <= 0:
                        incomplete_set_needs[(mpid, skey)].append(sid)

    slow_stores_by_prod: Dict[int, Set[int]] = defaultdict(set)
    for (pid, sid), (dns, _, _, _, _, _) in effective_store_days.items():
        if dns >= base_by_prod[pid]["family_slow_days"]:
            slow_stores_by_prod[pid].add(sid)

    dismantled_sets_by_store: Dict[Tuple[str, int], Tuple[int, str]] = {}
    exiting_models_by_store: Dict[int, Set[str]] = defaultdict(set)
    slow_candidates = sorted(
        [
            (pid, sid, info)
            for (pid, sid), info in effective_store_days.items()
            if info[0] >= base_by_prod[pid]["family_slow_days"]
        ],
        key=lambda x: (-x[2][0], x[0], x[1]),
    )

    decision_by_pair: Dict[Tuple[int, int], Dict[str, Any]] = {}
    for pid, sid, (dns, missing_entry, last_sale_str, skey, is_approx_set, unprot_q) in slow_candidates:
        rec = base_by_prod[pid]
        family = rec["family"]
        th_fam = get_doc5_family_thresholds(family, params)
        model_u = rec["model_name"].upper()
        origin_st = stores_by_id[sid]
        comp_sales = [
            {
                "store_id": s_id,
                "store_code": stores_by_id[s_id]["code"],
                "store_name": stores_by_id[s_id]["name"],
                "sold_12m": int(round(rec["sales_12m_by_store"].get(s_id, 0.0))),
                "exhibited_qty": int(round(rec["store_qty"].get(s_id, 0.0))),
            }
            for s_id in store_ids_ordered
        ]
        own_s12 = int(round(rec["sales_12m_by_store"].get(sid, 0.0)))

        best_other_sid: Optional[int] = None
        best_other_s12 = 0.0
        for cand_sid in rec["allowed_store_ids"]:
            if cand_sid == sid or cand_sid in slow_stores_by_prod.get(pid, set()):
                continue
            if (pid, cand_sid) in cooldown_same_store or rec["store_qty"].get(cand_sid, 0.0) > 0:
                continue
            cand_s12 = rec["sales_12m_by_store"].get(cand_sid, 0.0)
            if cand_s12 > best_other_s12 or (cand_s12 == best_other_s12 and best_other_sid is not None and cand_sid < best_other_sid):
                best_other_s12 = cand_s12
                best_other_sid = cand_sid

        set_target_sid: Optional[int] = None
        set_target_skey: Optional[str] = None
        set_target_approx = False
        if skey and (pid, skey) in incomplete_set_needs:
            origin_model_s12 = model_sales_12m_by_store.get(model_u, {}).get(sid, 0.0) if model_u else rec["sales_12m_by_store"].get(sid, 0.0)
            best_t_sales = -1.0
            for t_sid in incomplete_set_needs[(pid, skey)]:
                if t_sid == sid or t_sid not in rec["allowed_store_ids"] or (pid, t_sid) in cooldown_same_store:
                    continue
                t_model_s12 = model_sales_12m_by_store.get(model_u, {}).get(t_sid, 0.0) if model_u else rec["sales_12m_by_store"].get(t_sid, 0.0)
                if t_model_s12 > origin_model_s12 and t_model_s12 > best_t_sales:
                    best_t_sales = t_model_s12
                    set_target_sid = t_sid
                    set_target_skey = skey
                    set_target_approx = is_approx_set

        target_sid: Optional[int] = None
        cyc = compute_doc5_slow_cycle_discount(dns, family, params, current_discount_pct=rec["current_discount_pct"])
        cycle_disc = cyc["discount_pct"]

        # REGLAS DOC 5 SEC. 7.1 + COMPLETADO DE SETS SEC. 14
        if rec["is_discontinued"]:
            decision_step = 1
            action_code = "SALE_REMATAR"
            movement = "Sale: rematar y enviar a outlet"
            movement_short = "Sale"
            store_disc = max(rec["suggested_discount_pct"], cycle_disc)
            days_txt = dns if not missing_entry else "más de 2 años"
            explanation = f"Descontinuado con {days_txt} días sin venta en {origin_st['name']}. Sale a outlet."
        elif set_target_sid is not None:
            decision_step = 2
            action_code = "SALE_MOVER"
            t_name = stores_by_id[set_target_sid]["name"]
            t_s12 = int(round(rec["sales_12m_by_store"].get(set_target_sid, 0.0)))
            movement = "Completa set en otra tienda"
            movement_short = "Completa set en otra tienda"
            target_sid = set_target_sid
            store_disc = rec["suggested_discount_pct"]
            approx_tag = " (sugerencia aproximada por modelo y tela)" if set_target_approx else ""
            explanation = f"En {origin_st['name']} vendió {own_s12} pzas; completa set incompleto en {t_name} (vendió {t_s12} pzas en 12m){approx_tag}."
            if set_target_skey:
                dismantled_sets_by_store[(set_target_skey, sid)] = (pid, t_name)
        elif rec["suggested_discount_pct"] >= liquidation_pct:
            decision_step = 1
            action_code = "SALE_REMATAR"
            movement = "Sale: rematar y enviar a outlet"
            movement_short = "Sale"
            store_disc = max(rec["suggested_discount_pct"], cycle_disc)
            days_txt = dns if not missing_entry else "más de 2 años"
            explanation = f"Descuento sugerido {int(rec['suggested_discount_pct'])}% con {days_txt} días sin venta en {origin_st['name']}. Sale a outlet."
        elif best_other_sid is not None and best_other_s12 >= move_min_sales_12m:
            decision_step = 3
            action_code = "SALE_MOVER"
            t_name = stores_by_id[best_other_sid]["name"]
            movement = f"Sale: mover a {t_name}"
            movement_short = "Sale"
            target_sid = best_other_sid
            store_disc = rec["suggested_discount_pct"]
            explanation = f"En tu tienda vendió {own_s12} piezas; en {t_name} vendió {int(round(best_other_s12))}. Se mueve a donde rota."
            if skey:
                dismantled_sets_by_store[(skey, sid)] = (pid, t_name)
        elif rec["is_cedis_cat"] and rec["annualized_sales"] >= return_cedis_min_annual:
            decision_step = 4
            action_code = "REGRESA_CEDIS"
            movement = "Regresa a CEDIS"
            movement_short = "Regresa a CEDIS"
            store_disc = rec["suggested_discount_pct"]
            explanation = (
                f"Categoría entregada desde CEDIS con {rec['annualized_sales']:.1f} piezas/año en red "
                f"y {dns if not missing_entry else 'más de 2 años'} días sin venta en {origin_st['name']}. Regresa a CEDIS sin descuento de remate."
            )
        elif family != "accessories" or dns >= th_fam["step2_days"]:
            decision_step = 5
            action_code = "REMATE_EN_PISO"
            movement = "Remate en la tienda"
            movement_short = "Remate en la tienda"
            store_disc = max(rec["suggested_discount_pct"], cycle_disc)
            outlet_tag = " (superó 14d en 50%: sugerir outlet)" if cyc["suggest_outlet"] else ""
            explanation = (
                f"Lleva {dns if not missing_entry else 'más de 2 años'} días sin venta en {origin_st['name']} "
                f"(≥ {th_fam['step2_days']} días, familia {family}) sin otra tienda destino. Remate en piso al {int(store_disc)}%{outlet_tag}."
            )
        else:
            decision_step = 6
            action_code = "VIGILAR"
            movement = "Vigilar"
            movement_short = "Vigilar"
            store_disc = max(rec["suggested_discount_pct"], cycle_disc)
            explanation = (
                f"Accesorio con {dns} días sin venta en {origin_st['name']} ({th_fam['slow_days']}–{th_fam['step2_days'] - 1} días). "
                f"Descuento {int(store_disc)}% y revisión al llegar a {th_fam['step2_days']} días."
            )

        store_disc = round_discount_to_multiple_of_5(min(store_disc, max_disc_cap), step=disc_step, max_cap=max_disc_cap)
        if movement_short not in ("Vigilar", "Remate en la tienda") and model_u:
            exiting_models_by_store[sid].add(model_u)

        tot_sq = rec["store_qty"].get(sid, 0.0)
        ratio_unprot = (unprot_q / tot_sq) if tot_sq > 0 else 1.0
        unprot_cost = round(rec["store_cost"].get(sid, 0.0) * ratio_unprot, 2)

        decision_by_pair[(pid, sid)] = {
            "product_id": pid,
            "sku": rec["sku"],
            "name": rec["name"],
            "category": rec["category"],
            "broad_category": rec["broad_category"],
            "family": family,
            "creata_category": rec["creata_category"],
            "furniture_type": rec["furniture_type"],
            "model_name": rec["model_name"],
            "status": rec["status"],
            "supplier_id": rec["supplier_id"],
            "supplier_name": rec["supplier_name"],
            "photo_product_url": rec["photo_product_url"],
            "photo_finish_url": rec["photo_finish_url"],
            "store_id": sid,
            "store_code": origin_st["code"],
            "store_name": origin_st["name"],
            "pieces": int(round(unprot_q)),
            "cost_value": unprot_cost,
            "days_no_sale": dns,
            "days_label": "Más de 2 años" if missing_entry and dns >= 731 else f"{dns} días",
            "last_sale_date": last_sale_str,
            "own_sales_12m": own_s12,
            "network_sales_12m": int(round(rec["sales_12m_total"])),
            "adjusted_monthly_sales": rec["adjusted_monthly_sales"],
            "comparative_store_sales": comp_sales,
            "decision_step": decision_step,
            "action_code": action_code,
            "movement": movement,
            "movement_short": movement_short,
            "target_store_id": target_sid,
            "target_store_name": stores_by_id[target_sid]["name"] if target_sid else None,
            "suggested_discount_pct": store_disc,
            "suggest_outlet": bool(cyc["suggest_outlet"]),
            "list_price": rec["list_price"],
            "discounted_price": None if rec["price_review_flag"] else round(rec["list_price"] * (1.0 - store_disc / 100.0), 2),
            "price_review_flag": rec["price_review_flag"],
            "set_group_key": skey,
            "is_approximate_set": bool(is_approx_set),
            "movement_explanation": explanation,
            "reason": explanation,
        }

    # Segunda pasada de sets (Sec. 14): nunca dejar un set incompleto en piso
    for (skey, origin_sid), (trig_pid, target_st_name) in dismantled_sets_by_store.items():
        is_approx = bool(set_is_approx.get(skey, False))
        for mpid, _ in set_members.get(skey, []):
            if mpid == trig_pid:
                continue
            if (mpid, origin_sid) in decision_by_pair:
                entry = decision_by_pair[(mpid, origin_sid)]
                if entry["decision_step"] in (5, 6):
                    entry["decision_step"] = 4
                    entry["action_code"] = "REGRESA_CEDIS"
                    entry["movement"] = "Regresa a CEDIS"
                    entry["movement_short"] = "Regresa a CEDIS"
                    entry["target_store_id"] = None
                    entry["target_store_name"] = None
                    entry["suggested_discount_pct"] = base_by_prod[mpid]["suggested_discount_pct"]
                    entry["movement_explanation"] = (
                        f"Acompañante de set desarmado (pieza enviada a {target_st_name}): "
                        f"regresa a CEDIS para no dejar set incompleto en piso{' (aproximada)' if is_approx else ''}."
                    )
                    entry["reason"] = entry["movement_explanation"]
                    if entry["model_name"]:
                        exiting_models_by_store[origin_sid].add(entry["model_name"].upper())
            elif mpid in base_by_prod and base_by_prod[mpid]["store_qty"].get(origin_sid, 0.0) > 0:
                mrec = base_by_prod[mpid]
                orig_st = stores_by_id[origin_sid]
                comp_sales = [
                    {
                        "store_id": s_id,
                        "store_code": stores_by_id[s_id]["code"],
                        "store_name": stores_by_id[s_id]["name"],
                        "sold_12m": int(round(mrec["sales_12m_by_store"].get(s_id, 0.0))),
                        "exhibited_qty": int(round(mrec["store_qty"].get(s_id, 0.0))),
                    }
                    for s_id in store_ids_ordered
                ]
                expl = (
                    f"Sale con el set completo (otra pieza se mueve a {target_st_name}): "
                    f"regresa a CEDIS para venta en toda la red{' (aproximada)' if is_approx else ''}."
                )
                d_raw = raw_store_days.get((mpid, origin_sid), (0, False, None, mrec["store_qty"].get(origin_sid, 0.0)))
                decision_by_pair[(mpid, origin_sid)] = {
                    "product_id": mpid,
                    "sku": mrec["sku"],
                    "name": mrec["name"],
                    "category": mrec["category"],
                    "broad_category": mrec["broad_category"],
                    "family": mrec["family"],
                    "creata_category": mrec["creata_category"],
                    "furniture_type": mrec["furniture_type"],
                    "model_name": mrec["model_name"],
                    "status": mrec["status"],
                    "supplier_id": mrec["supplier_id"],
                    "supplier_name": mrec["supplier_name"],
                    "photo_product_url": mrec["photo_product_url"],
                    "photo_finish_url": mrec["photo_finish_url"],
                    "store_id": origin_sid,
                    "store_code": orig_st["code"],
                    "store_name": orig_st["name"],
                    "pieces": int(round(mrec["store_qty"].get(origin_sid, 0.0))),
                    "cost_value": round(mrec["store_cost"].get(origin_sid, 0.0), 2),
                    "days_no_sale": d_raw[0],
                    "days_label": f"{d_raw[0]} días",
                    "last_sale_date": d_raw[2],
                    "own_sales_12m": int(round(mrec["sales_12m_by_store"].get(origin_sid, 0.0))),
                    "network_sales_12m": int(round(mrec["sales_12m_total"])),
                    "adjusted_monthly_sales": mrec["adjusted_monthly_sales"],
                    "comparative_store_sales": comp_sales,
                    "decision_step": 4,
                    "action_code": "REGRESA_CEDIS",
                    "movement": "Regresa a CEDIS",
                    "movement_short": "Regresa a CEDIS",
                    "target_store_id": None,
                    "target_store_name": None,
                    "suggested_discount_pct": mrec["suggested_discount_pct"],
                    "suggest_outlet": False,
                    "list_price": mrec["list_price"],
                    "discounted_price": None if mrec["price_review_flag"] else round(mrec["list_price"] * (1.0 - mrec["suggested_discount_pct"] / 100.0), 2),
                    "price_review_flag": mrec["price_review_flag"],
                    "set_group_key": skey,
                    "is_approximate_set": is_approx,
                    "movement_explanation": expl,
                    "reason": expl,
                }
                if mrec["model_name"]:
                    exiting_models_by_store[origin_sid].add(mrec["model_name"].upper())

    # Regla global DOC 5 Sec. 7.3 / Sec. 14: nunca enviar a una tienda un modelo que está saliendo de esa tienda
    for entry in decision_by_pair.values():
        tsid = entry.get("target_store_id")
        m_u = (entry.get("model_name") or "").upper()
        if tsid is not None and m_u and m_u in exiting_models_by_store.get(int(tsid), set()):
            rec = base_by_prod[entry["product_id"]]
            th_f = get_doc5_family_thresholds(rec["family"], params)
            if rec["is_cedis_cat"] and rec["annualized_sales"] >= return_cedis_min_annual:
                entry["decision_step"] = 4
                entry["action_code"] = "REGRESA_CEDIS"
                entry["movement"] = "Regresa a CEDIS"
                entry["movement_short"] = "Regresa a CEDIS"
                entry["target_store_id"] = None
                entry["target_store_name"] = None
                entry["movement_explanation"] = (
                    f"El modelo {entry['model_name']} ya está saliendo de {stores_by_id[tsid]['name']} en este corte; regresa a CEDIS."
                )
                entry["reason"] = entry["movement_explanation"]
            elif rec["family"] != "accessories" or entry["days_no_sale"] >= th_f["step2_days"]:
                entry["decision_step"] = 5
                entry["action_code"] = "REMATE_EN_PISO"
                entry["movement"] = "Remate en la tienda"
                entry["movement_short"] = "Remate en la tienda"
                entry["target_store_id"] = None
                entry["target_store_name"] = None
                entry["movement_explanation"] = (
                    f"El modelo {entry['model_name']} ya está saliendo de {stores_by_id[tsid]['name']} en este corte; se remata en tienda."
                )
                entry["reason"] = entry["movement_explanation"]

    slow_rows = sorted(
        decision_by_pair.values(),
        key=lambda r: (-r["days_no_sale"], r["decision_step"], r["product_id"], r["store_id"]),
    )

    # PASO 4 y PASO 5 (DOC 5 Sec. 7.2): Almacén sin exhibir + Tienda ideal 24m (Casa Creata 70% PC)
    def _effective_store_metric(sid: int, own_val: float, ref_val: float) -> float:
        is_cc = str(stores_by_id[sid].get("code") or "").upper() == "CC"
        if is_cc or store_age_days.get(sid, 0) < new_store_ref_months * 30:
            return max(own_val, casa_ref_share * ref_val)
        return own_val

    def _rank_ideal_stores(rec: Dict[str, Any]) -> Tuple[List[int], str]:
        pid = rec["product_id"]
        model_u = rec["model_name"].upper()
        cat_b = rec["broad_category"]
        candidates = [
            sid for sid in rec["allowed_store_ids"]
            if (pid, sid) not in cooldown_same_store
            and (not model_u or model_u not in exiting_models_by_store.get(sid, set()))
        ]
        if not candidates:
            candidates = list(rec["allowed_store_ids"]) or list(store_ids_ordered)
        scored = []
        for sid in candidates:
            ref_sid = store_ref_id.get(sid)
            c1 = _effective_store_metric(sid, rec["sales_24m_by_store"].get(sid, 0.0), rec["sales_24m_by_store"].get(ref_sid, 0.0) if ref_sid else 0.0)
            c2 = _effective_store_metric(
                sid,
                model_sales_24m_by_store.get(model_u, {}).get(sid, 0.0) if model_u else 0.0,
                model_sales_24m_by_store.get(model_u, {}).get(ref_sid, 0.0) if (model_u and ref_sid) else 0.0,
            )
            c3 = _effective_store_metric(
                sid,
                cat_sales_24m_by_store.get(cat_b, {}).get(sid, 0.0),
                cat_sales_24m_by_store.get(cat_b, {}).get(ref_sid, 0.0) if ref_sid else 0.0,
            )
            scored.append((c1, c2, c3, sid))
        scored.sort(key=lambda x: (-x[0], -x[1], -x[2], x[3]))
        ranked_sids = [x[3] for x in scored]
        if not scored:
            return [], "sin historia propia"
        top_c1, top_c2, top_c3, top_sid = scored[0]
        st_name = stores_by_id[top_sid]["name"]
        if top_c1 > 0:
            why = f"Mayor venta de la clave en 24m en {st_name} ({top_c1:.0f} pzas)"
        elif top_c2 > 0:
            why = f"Mayor venta del modelo en 24m en {st_name} ({top_c2:.0f} pzas)"
        elif top_c3 > 0:
            why = f"Sin historia propia — mayor venta de categoría {cat_b} en 24m en {st_name} ({top_c3:.0f} pzas)"
        else:
            why = f"Sin historia propia — asignado a {st_name}"
        return ranked_sids, why

    unexhibited_rows: List[Dict[str, Any]] = []
    for pid, rec in base_by_prod.items():
        if rec["cedis_qty"] <= 0 or sum(rec["store_qty"].values()) > 0 or rec["outlet_qty"] > 0:
            continue
        if pid in cooldown_almacen_60d:
            continue

        cov = rec["coverage_raw"]
        if rec["is_discontinued"]:
            grp = "Descontinuado"
        elif rec["is_new"]:
            grp = "Recién llegado"
        elif rec["sales_12m_total"] > 0 and cov is not None and cov <= rotates_no_display_cov:
            grp = "Rota sin exhibir"
        elif rec["sales_12m_total"] <= 0:
            grp = "Sin venta en 12 meses"
        else:
            grp = "Vende poco para lo que hay"

        ranked_sids, ideal_why = _rank_ideal_stores(rec)
        ideal_sid = ranked_sids[0] if ranked_sids else None
        # Prioridad DOC 5 Sec. 7.3: recién llegados primero -> TOP / ganador faltante -> mayor valor
        if rec["is_new"]:
            entry_priority = 0
        elif rec["is_top"]:
            entry_priority = 1
        elif ideal_sid and rec["model_name"] and rec["model_name"].upper() in winner_models_missing_by_store.get(ideal_sid, set()):
            entry_priority = 2
        else:
            entry_priority = 3

        unexhibited_rows.append({
            "product_id": pid,
            "sku": rec["sku"],
            "name": rec["name"],
            "category": rec["category"],
            "broad_category": rec["broad_category"],
            "creata_category": rec["creata_category"],
            "furniture_type": rec["furniture_type"],
            "model_name": rec["model_name"],
            "status": rec["status"],
            "supplier_id": rec["supplier_id"],
            "supplier_name": rec["supplier_name"],
            "photo_product_url": rec["photo_product_url"],
            "photo_finish_url": rec["photo_finish_url"],
            "group": grp,
            "is_new": rec["is_new"],
            "cedis_pieces": int(round(rec["cedis_qty"])),
            "cost_value": round(rec["cedis_cost"], 2),
            "age_days": rec["age_days"],
            "months_available": rec["months_available"],
            "adjusted_monthly_sales": rec["adjusted_monthly_sales"],
            "coverage_months": rec["coverage_months"],
            "sales_12m": int(round(rec["sales_12m_total"])),
            "ideal_store_id": ideal_sid,
            "ideal_store_name": stores_by_id[ideal_sid]["name"] if ideal_sid else None,
            "ranked_store_ids": ranked_sids,
            "ideal_reason": ideal_why,
            "entry_priority": entry_priority,
            "assigned_store_id": None,
            "assigned_store_name": None,
            "paired_exit_product_id": None,
            "paired_exit_sku": None,
            "paired_exit_name": None,
            "pairing_status": "No aplica" if grp in ("Descontinuado", "Rota sin exhibir") else "En espera de lugar",
        })

    # PASO 6 (DOC 5 Sec. 7.3): Pareja entra y sale (misma categoría amplia, recién llegados -> mayor valor)
    available_exits: Dict[Tuple[int, str], List[Dict[str, Any]]] = defaultdict(list)
    for sr in slow_rows:
        if sr["movement_short"] not in ("Vigilar", "Remate en la tienda"):
            available_exits[(sr["store_id"], sr["broad_category"])].append(sr)
    for k_ex in available_exits:
        available_exits[k_ex].sort(key=lambda r: (-r["days_no_sale"], r["product_id"]))

    used_exit_keys: Set[Tuple[int, int]] = set()
    eligible_entries = [
        u for u in unexhibited_rows if u["group"] in ("Recién llegado", "Sin venta en 12 meses", "Vende poco para lo que hay")
    ]
    eligible_entries.sort(key=lambda u: (u["entry_priority"], -u["cost_value"], u["product_id"]))

    for ent in eligible_entries:
        bc = ent["broad_category"]
        ftype = ent["furniture_type"]
        m_u = (ent["model_name"] or "").upper()
        matched_exit: Optional[Dict[str, Any]] = None
        matched_sid: Optional[int] = None
        for cand_sid in ent["ranked_store_ids"]:
            if m_u and m_u in exiting_models_by_store.get(cand_sid, set()):
                continue
            if (ent["product_id"], cand_sid) in cooldown_same_store:
                continue
            pool = available_exits.get((cand_sid, bc), [])
            for ex in pool:
                if (ex["product_id"], ex["store_id"]) not in used_exit_keys and ex["furniture_type"] == ftype:
                    matched_exit, matched_sid = ex, cand_sid
                    break
            if matched_exit is not None:
                break
            for ex in pool:
                if (ex["product_id"], ex["store_id"]) not in used_exit_keys:
                    matched_exit, matched_sid = ex, cand_sid
                    break
            if matched_exit is not None:
                break

        if matched_exit is not None and matched_sid is not None:
            used_exit_keys.add((matched_exit["product_id"], matched_exit["store_id"]))
            ent["assigned_store_id"] = matched_sid
            ent["assigned_store_name"] = stores_by_id[matched_sid]["name"]
            ent["paired_exit_product_id"] = matched_exit["product_id"]
            ent["paired_exit_sku"] = matched_exit["sku"]
            ent["paired_exit_name"] = matched_exit["name"]
            ent["pairing_status"] = "Con pareja"
        else:
            ent["assigned_store_id"] = ent["ideal_store_id"]
            ent["assigned_store_name"] = ent["ideal_store_name"]
            ent["pairing_status"] = "En espera de lugar"

    unexhibited_rows.sort(
        key=lambda u: (
            0 if u["pairing_status"] == "Con pareja" else (1 if u["pairing_status"] == "En espera de lugar" else 2),
            0 if u["is_new"] else 1,
            -u["cost_value"],
            u["product_id"],
        )
    )

    # PASO 8 (DOC 5 Sec. 7.4): Órdenes sin coherencia (`years_covered = inc_q / (adjusted_monthly_sales * 12)`)
    incoherent_po_rows: List[Dict[str, Any]] = []
    for pid, rec in base_by_prod.items():
        if rec["incoming_qty"] <= 0:
            continue
        cov = rec["coverage_raw"]
        adj_m_raw = rec["adjusted_monthly_sales_raw"]
        annual_rate = adj_m_raw * 12.0
        po_cov_months = (rec["incoming_qty"] / adj_m_raw) if adj_m_raw > 0 else None

        is_incoherent = (
            rec["is_discontinued"]
            or (rec["sales_12m_total"] <= 0 and not rec["is_new"])
            or (cov is not None and cov > incoherent_po_cov_months)
            or (po_cov_months is not None and po_cov_months > incoherent_po_cov_months)
        )
        if not is_incoherent:
            continue

        prod_bets = po_bets_active.get(pid) or []
        has_prod_level_bet = any(b.get("po_id") is None for b in prod_bets)
        po_lines_prod = incoming_lines_by_prod.get(pid, [])
        non_bet_lines = [l for l in po_lines_prod if not l["is_bet"]]
        if has_prod_level_bet or (po_lines_prod and not non_bet_lines):
            continue

        inc_q = sum(float(l["qty_pending"]) for l in non_bet_lines) if non_bet_lines else rec["incoming_qty"]
        inc_c = sum(float(l["pending_cost"]) for l in non_bet_lines) if non_bet_lines else rec["incoming_cost"]
        s12 = rec["sales_12m_total"]
        if annual_rate <= 0:
            years_cov: Optional[float] = None
            if rec["is_discontinued"]:
                reading = f"Orden abierta en producto {rec['creata_category']}: cancelar o renegociar"
            else:
                reading = "Sin venta en 12 meses: confirmar si es apuesta o error"
        else:
            years_cov = round(inc_q / annual_rate, 1)
            if rec["is_discontinued"]:
                reading = f"Producto {rec['creata_category']} con orden abierta ({years_cov:.1f} años de venta)"
            elif years_cov >= 3.0:
                reading = f"La orden cubre {years_cov:.1f} años de venta ajustada: posible error de captura"
            elif years_cov >= 1.0:
                reading = f"La orden cubre {years_cov:.1f} años de venta ajustada: reducir o escalonar"
            else:
                reading = f"La orden cubre {years_cov:.1f} años de venta ajustada: posponer"

        incoherent_po_rows.append({
            "product_id": pid,
            "sku": rec["sku"],
            "name": rec["name"],
            "category": rec["category"],
            "creata_category": rec["creata_category"],
            "supplier_id": rec["supplier_id"],
            "supplier_name": rec["supplier_name"],
            "photo_product_url": rec["photo_product_url"],
            "photo_finish_url": rec["photo_finish_url"],
            "stock_qty": int(round(rec["total_stock_qty"])),
            "incoming_qty": int(round(inc_q)),
            "incoming_cost": round(inc_c, 2),
            "sales_12m": int(round(s12)),
            "months_available": rec["months_available"],
            "adjusted_monthly_sales": rec["adjusted_monthly_sales"],
            "coverage_months": rec["coverage_months"],
            "years_covered": years_cov,
            "reading": reading,
            "reason": reading,
            "po_lines": non_bet_lines,
            "primary_po_id": non_bet_lines[0]["po_id"] if non_bet_lines else None,
            "primary_po_number": non_bet_lines[0]["po_number"] if non_bet_lines else "",
        })
    incoherent_po_rows.sort(key=lambda r: (-r["incoming_cost"], r["product_id"]))

    # VISTA POR TIENDA UNIFICADA
    store_view_by_id: Dict[int, List[Dict[str, Any]]] = {sid: [] for sid in store_ids_ordered}
    for sr in slow_rows:
        store_view_by_id[sr["store_id"]].append({
            "product_id": sr["product_id"],
            "sku": sr["sku"],
            "name": sr["name"],
            "category": sr["category"],
            "creata_category": sr["creata_category"],
            "supplier_id": sr["supplier_id"],
            "supplier_name": sr["supplier_name"],
            "photo_product_url": sr["photo_product_url"],
            "photo_finish_url": sr["photo_finish_url"],
            "store_id": sr["store_id"],
            "store_name": sr["store_name"],
            "movement": sr["movement_short"],
            "movement_detail": sr["movement"],
            "action_code": sr["action_code"],
            "decision_step": sr["decision_step"],
            "pieces": sr["pieces"],
            "days_no_sale": sr["days_no_sale"],
            "days_label": sr["days_label"],
            "suggested_discount_pct": sr["suggested_discount_pct"],
            "suggest_outlet": sr["suggest_outlet"],
            "list_price": sr["list_price"],
            "discounted_price": sr["discounted_price"],
            "price_review_flag": sr["price_review_flag"],
            "target_store_id": sr["target_store_id"],
            "target_store_name": sr["target_store_name"],
            "paired_product_id": None,
            "paired_product_name": None,
            "set_group_key": sr["set_group_key"],
            "is_approximate_set": sr["is_approximate_set"],
            "comparative_store_sales": sr["comparative_store_sales"],
            "movement_explanation": sr["movement_explanation"],
            "requires_return_inspection": sr["movement_short"] == "Regresa a CEDIS",
        })
        if sr["target_store_id"] is not None and sr["target_store_id"] in store_view_by_id:
            tsid = int(sr["target_store_id"])
            store_view_by_id[tsid].append({
                "product_id": sr["product_id"],
                "sku": sr["sku"],
                "name": sr["name"],
                "category": sr["category"],
                "creata_category": sr["creata_category"],
                "supplier_id": sr["supplier_id"],
                "supplier_name": sr["supplier_name"],
                "photo_product_url": sr["photo_product_url"],
                "photo_finish_url": sr["photo_finish_url"],
                "store_id": tsid,
                "store_name": stores_by_id[tsid]["name"],
                "movement": "Llega de otra tienda",
                "movement_detail": f"Llega desde {sr['store_name']}",
                "action_code": "LLEGA_TIENDA",
                "decision_step": sr["decision_step"],
                "pieces": sr["pieces"],
                "days_no_sale": 0,
                "days_label": "—",
                "suggested_discount_pct": base_by_prod[sr["product_id"]]["suggested_discount_pct"],
                "suggest_outlet": False,
                "list_price": sr["list_price"],
                "discounted_price": base_by_prod[sr["product_id"]]["discounted_price"],
                "price_review_flag": sr["price_review_flag"],
                "origin_store_id": sr["store_id"],
                "origin_store_name": sr["store_name"],
                "target_store_id": tsid,
                "target_store_name": stores_by_id[tsid]["name"],
                "paired_product_id": None,
                "paired_product_name": None,
                "set_group_key": sr["set_group_key"],
                "is_approximate_set": sr["is_approximate_set"],
                "comparative_store_sales": sr["comparative_store_sales"],
                "movement_explanation": (
                    f"No rotó en {sr['store_name']} ({sr['days_label']}) y en {stores_by_id[tsid]['name']} "
                    f"vendió {int(round(base_by_prod[sr['product_id']]['sales_12m_by_store'].get(tsid, 0.0)))} pzas en 12m."
                ),
                "requires_return_inspection": False,
            })

    for ent in unexhibited_rows:
        if ent["pairing_status"] != "Con pareja" or ent["assigned_store_id"] is None:
            continue
        tsid = int(ent["assigned_store_id"])
        rec = base_by_prod[ent["product_id"]]
        comp_sales = [
            {
                "store_id": s_id,
                "store_code": stores_by_id[s_id]["code"],
                "store_name": stores_by_id[s_id]["name"],
                "sold_12m": int(round(rec["sales_12m_by_store"].get(s_id, 0.0))),
                "exhibited_qty": int(round(rec["store_qty"].get(s_id, 0.0))),
            }
            for s_id in store_ids_ordered
        ]
        store_view_by_id[tsid].append({
            "product_id": ent["product_id"],
            "sku": ent["sku"],
            "name": ent["name"],
            "category": ent["category"],
            "creata_category": ent["creata_category"],
            "supplier_id": ent["supplier_id"],
            "supplier_name": ent["supplier_name"],
            "photo_product_url": ent["photo_product_url"],
            "photo_finish_url": ent["photo_finish_url"],
            "store_id": tsid,
            "store_name": stores_by_id[tsid]["name"],
            "movement": "Entra de CEDIS",
            "movement_detail": f"Sustituye a {ent['paired_exit_name'] or ent['paired_exit_sku']}",
            "action_code": "ENTRA_CEDIS",
            "decision_step": 0,
            "pieces": 1,
            "days_no_sale": ent["age_days"],
            "days_label": f"{ent['age_days']} días",
            "suggested_discount_pct": rec["suggested_discount_pct"],
            "suggest_outlet": False,
            "list_price": rec["list_price"],
            "discounted_price": rec["discounted_price"],
            "price_review_flag": rec["price_review_flag"],
            "target_store_id": tsid,
            "target_store_name": stores_by_id[tsid]["name"],
            "paired_product_id": ent["paired_exit_product_id"],
            "paired_product_name": ent["paired_exit_name"],
            "paired_product_sku": ent["paired_exit_sku"],
            "set_group_key": None,
            "is_approximate_set": False,
            "comparative_store_sales": comp_sales,
            "movement_explanation": f"{ent['ideal_reason']}. Entra en lugar de {ent['paired_exit_name'] or ent['paired_exit_sku']}.",
            "requires_return_inspection": False,
        })

    # INDICADORES REGRESO A CEDIS (Sec. 14) y SEGUIMIENTO CORTE ANTERIOR (Sec. 5 y 10)
    returns_cedis_rows = [r for r in slow_rows if r["movement_short"] == "Regresa a CEDIS"]
    returns_by_store: Dict[int, Dict[str, Any]] = {
        sid: {"store_id": sid, "store_name": stores_by_id[sid]["name"], "combinations": 0, "pieces": 0, "cost_value": 0.0}
        for sid in store_ids_ordered
    }
    for rr in returns_cedis_rows:
        st_b = returns_by_store[rr["store_id"]]
        st_b["combinations"] += 1
        st_b["pieces"] += rr["pieces"]
        st_b["cost_value"] = round(st_b["cost_value"] + rr["cost_value"], 2)

    insp_stats_by_store: Dict[int, Dict[str, Any]] = {
        sid: {"store_id": sid, "store_name": stores_by_id[sid]["name"], "total_inspected": 0, "good_count": 0, "good_pct": None, "sold_60d_after": 0}
        for sid in store_ids_ordered
    }
    try:
        for ir in conn.execute(
            "SELECT origin_store_id, verdict, product_id, inspected_at FROM return_inspections WHERE stage = 'cedis' AND verdict != 'pendiente'"
        ).fetchall():
            osid = int(ir["origin_store_id"])
            if osid not in insp_stats_by_store:
                continue
            insp_stats_by_store[osid]["total_inspected"] += 1
            if ir["verdict"] == "buen_estado":
                insp_stats_by_store[osid]["good_count"] += 1
                id_dt = parse_date(ir["inspected_at"])
                if id_dt:
                    d60_end = (id_dt + timedelta(days=60)).isoformat()
                    sold_row = conn.execute(
                        "SELECT COALESCE(SUM(units), 0) FROM sales_history WHERE product_id = ? AND sale_date >= ? AND sale_date <= ? AND channel = 'Tienda' AND is_return = 0",
                        (int(ir["product_id"]), id_dt.isoformat(), d60_end),
                    ).fetchone()
                    insp_stats_by_store[osid]["sold_60d_after"] += int(round(float(sold_row[0] or 0.0)))
        for st_i in insp_stats_by_store.values():
            if st_i["total_inspected"] > 0:
                st_i["good_pct"] = round(st_i["good_count"] / st_i["total_inspected"] * 100.0, 1)
    except sqlite3.OperationalError:
        pass

    prev_header: Dict[str, Any] = {}
    followup = {
        "has_previous_cut": False,
        "previous_cut_id": None,
        "previous_cut_date": None,
        "total_suggested": 0,
        "accepted": 0,
        "rejected": 0,
        "executed": 0,
        "pending": 0,
        "execution_pct": 0.0,
        "units_sold_30d_after": 0,
    }
    try:
        pc_row = conn.execute("SELECT * FROM inventory_analysis_cuts ORDER BY cut_date DESC, id DESC LIMIT 1").fetchone()
        if pc_row:
            prev_cut = dict(pc_row)
            prev_header = json.loads(prev_cut.get("header_json") or "{}")
            pc_id = int(prev_cut["id"])
            items_prev = rows_to_dicts(conn.execute("SELECT * FROM inventory_analysis_cut_items WHERE cut_id = ?", (pc_id,)).fetchall())
            tot_p = len(items_prev)
            acc_p = sum(1 for x in items_prev if x["status"] == "aceptada")
            rej_p = sum(1 for x in items_prev if x["status"] == "rechazada")
            exe_p = sum(1 for x in items_prev if x["status"] == "ejecutada")
            pen_p = sum(1 for x in items_prev if x["status"] == "pendiente")
            sold_30_sum = 0.0
            for x in items_prev:
                if x["status"] == "ejecutada" and x.get("executed_at") and x.get("product_id"):
                    ex_dt = parse_date(x["executed_at"])
                    if ex_dt:
                        end_30 = (ex_dt + timedelta(days=30)).isoformat()
                        if x.get("target_store_id") or x.get("store_id"):
                            t_st = int(x.get("target_store_id") or x.get("store_id"))
                            s30 = conn.execute(
                                "SELECT COALESCE(SUM(units), 0) FROM sales_history WHERE product_id = ? AND store_id = ? AND sale_date >= ? AND sale_date <= ? AND channel='Tienda' AND is_return=0",
                                (int(x["product_id"]), t_st, ex_dt.isoformat(), end_30),
                            ).fetchone()[0]
                        else:
                            s30 = conn.execute(
                                "SELECT COALESCE(SUM(units), 0) FROM sales_history WHERE product_id = ? AND sale_date >= ? AND sale_date <= ? AND channel='Tienda' AND is_return=0",
                                (int(x["product_id"]), ex_dt.isoformat(), end_30),
                            ).fetchone()[0]
                        sold_30_sum += float(s30 or 0.0)
            followup = {
                "has_previous_cut": True,
                "previous_cut_id": pc_id,
                "previous_cut_date": prev_cut["cut_date"],
                "total_suggested": tot_p,
                "accepted": acc_p,
                "rejected": rej_p,
                "executed": exe_p,
                "pending": pen_p,
                "execution_pct": round((exe_p / tot_p) * 100.0, 1) if tot_p > 0 else 0.0,
                "units_sold_30d_after": int(round(sold_30_sum)),
            }
    except sqlite3.OperationalError:
        pass

    # ENCABEZADO: 4 KPIs con semáforo y delta vs corte anterior
    where_locations_list = []
    for key in ["CEDIS", *[f"STORE_{s['id']}" for s in stores], "OUTLET", "REZAGADOS"]:
        w = where_loc_totals[key]
        where_locations_list.append({
            "key": key,
            "label": w["label"],
            "store_id": w.get("store_id"),
            "pieces": int(w["pieces"]),
            "cost_value": round(w["cost_value"], 2),
        })

    inv_total_cost = round(sum(w["cost_value"] for w in where_locations_list), 2)
    inv_total_pieces = sum(w["pieces"] for w in where_locations_list)
    slow_total_cost = round(sum(r["cost_value"] for r in slow_rows), 2)
    slow_remate_count = sum(1 for r in slow_rows if r["action_code"] in ("REMATE_EN_PISO", "SALE_REMATAR"))
    unexh_total_cost = round(sum(u["cost_value"] for u in unexhibited_rows), 2)
    unexh_total_pieces = sum(u["cedis_pieces"] for u in unexhibited_rows)
    po_inc_total_cost = round(sum(o["incoming_cost"] for o in incoherent_po_rows), 2)
    po_inc_total_pieces = sum(o["incoming_qty"] for o in incoherent_po_rows)

    def _kpi_sem(ratio: float, amber: float, red: float) -> str:
        return "rojo" if ratio >= red else ("ámbar" if ratio >= amber else "verde")

    header_kpis = {
        "inventory_total_cost": {
            "label": "Valor del inventario a costo",
            "value": inv_total_cost,
            "pieces": inv_total_pieces,
            "semaphore": "verde",
            **_semaphore_delta(inv_total_cost, (prev_header.get("inventory_total_cost") or {}).get("value"), lower_is_better=False),
        },
        "slow_in_stores_cost": {
            "label": "Valor de lo lento en tiendas",
            "value": slow_total_cost,
            "count": len(slow_rows),
            "count_150_plus": slow_remate_count,
            "semaphore": _kpi_sem((slow_total_cost / inv_total_cost) if inv_total_cost > 0 else 0.0, 0.10, 0.20),
            **_semaphore_delta(slow_total_cost, (prev_header.get("slow_in_stores_cost") or {}).get("value"), lower_is_better=True),
        },
        "cedis_unexhibited_cost": {
            "label": "Valor en CEDIS sin exhibir",
            "value": unexh_total_cost,
            "count": len(unexhibited_rows),
            "pieces": unexh_total_pieces,
            "semaphore": _kpi_sem((unexh_total_cost / inv_total_cost) if inv_total_cost > 0 else 0.0, 0.08, 0.15),
            **_semaphore_delta(unexh_total_cost, (prev_header.get("cedis_unexhibited_cost") or {}).get("value"), lower_is_better=True),
        },
        "incoherent_orders_cost": {
            "label": "Costo de órdenes sin coherencia",
            "value": po_inc_total_cost,
            "count": len(incoherent_po_rows),
            "pieces": po_inc_total_pieces,
            "semaphore": _kpi_sem((po_inc_total_cost / inv_total_cost) if inv_total_cost > 0 else 0.0, 0.08, 0.15),
            **_semaphore_delta(po_inc_total_cost, (prev_header.get("incoherent_orders_cost") or {}).get("value"), lower_is_better=True),
        },
    }

    # Filtros globales
    def _matches_filters(item: Dict[str, Any], *, check_store: bool = True) -> bool:
        if category_filter and str(item.get("category") or "") != category_filter:
            return False
        if supplier_filter is not None and item.get("supplier_id") is not None and int(item.get("supplier_id")) != int(supplier_filter):
            return False
        if supplier_filter is not None and "supplier_id" in item and item.get("supplier_id") is None:
            return False
        if check_store and store_filter is not None:
            sid_it = item.get("store_id") or item.get("assigned_store_id") or item.get("ideal_store_id") or item.get("to_store_id")
            if sid_it is not None and int(sid_it) != int(store_filter):
                return False
        return True

    filtered_slow = [r for r in slow_rows if _matches_filters(r, check_store=True)]
    filtered_unexh = [r for r in unexhibited_rows if _matches_filters(r, check_store=True)]
    filtered_winners = [r for r in winners_rows if _matches_filters(r, check_store=False)]
    filtered_pos = [r for r in incoherent_po_rows if _matches_filters(r, check_store=False)]
    filtered_discs = [r for r in suggested_discounts_rows if _matches_filters(r, check_store=False)]
    filtered_no_disc = [r for r in no_discount_rows if _matches_filters(r, check_store=False)]
    filtered_out = [r for r in out_of_analysis_rows if _matches_filters(r, check_store=False)]

    # Secciones DOC 5 serializables y filtradas por alcance (`store_filter` / `category_filter` / `supplier_filter`)
    filtered_display_protected = [
        r for r in prot_bundle["display_protected"]
        if (store_filter is None or int(r["store_id"]) == int(store_filter))
        and (not category_filter or str(r.get("category") or "") == category_filter)
    ]
    filtered_bed_kit_board = [
        r for r in prot_bundle["bed_kit_board"]
        if store_filter is None or int(r["store_id"]) == int(store_filter)
    ]
    filtered_kit_transfers = [
        t for t in prot_bundle["kit_transfer_suggestions"]
        if store_filter is None
        or (t.get("to_store_id") is not None and int(t["to_store_id"]) == int(store_filter))
        or (t.get("from_store_id") is not None and int(t["from_store_id"]) == int(store_filter))
    ]
    protected_display_section = _json_safe_keys({
        "beds_by_store_size": {
            str(sid): sz_map
            for sid, sz_map in prot_bundle["beds_by_store_size"].items()
            if store_filter is None or int(sid) == int(store_filter)
        },
        "protected_qty_by_prod": {str(pid_k): qv for pid_k, qv in prot_by_p.items()},
        "protected_qty_by_prod_store": {
            f"{pid_k}:{sid_k}": qv
            for (pid_k, sid_k), qv in prot_by_ps.items()
            if store_filter is None or int(sid_k) == int(store_filter)
        },
        "bed_kit_board": filtered_bed_kit_board,
        "kit_transfer_suggestions": filtered_kit_transfers,
        "display_protected": filtered_display_protected,
        "replenishment_policy": prot_bundle["replenishment_policy"],
        "summary": prot_bundle["summary"],
    })

    doc5_discounts_section = _json_safe_keys({
        "by_product": {
            str(pid_k): rec_v
            for pid_k, rec_v in disc_bundle["by_product"].items()
            if _matches_filters(rec_v, check_store=False)
        },
        "discounts_by_product": [r for r in disc_bundle["discounts_by_product"] if _matches_filters(r, check_store=False)],
        "new_in_evaluation": [r for r in disc_bundle["new_in_evaluation"] if _matches_filters(r, check_store=False)],
        "no_discount": [r for r in disc_bundle["no_discount"] if _matches_filters(r, check_store=False)],
        "top_with_excess": [r for r in disc_bundle["top_with_excess"] if _matches_filters(r, check_store=False)],
        "out_of_analysis": [r for r in disc_bundle["out_of_analysis"] if (not category_filter or str(r.get("category") or "") == category_filter)],
        "summary": disc_bundle["summary"],
    })

    doc5_redistribution_section = _json_safe_keys({
        "slow_by_store": {
            str(sid): [r for r in rows_st if (not category_filter or str(r.get("category") or "") == category_filter)]
            for sid, rows_st in red_bundle["slow_by_store"].items()
            if store_filter is None or int(sid) == int(store_filter)
        },
        "unexhibited_warehouse": [
            r for r in red_bundle["unexhibited_warehouse"]
            if (store_filter is None or r.get("ideal_store_id") == int(store_filter))
            and (not category_filter or str(r.get("category") or "") == category_filter)
        ],
        "unexhibited_group_counts": red_bundle["unexhibited_group_counts"],
        "enter_exit_pairs": [
            r for r in red_bundle["enter_exit_pairs"]
            if store_filter is None or int(r["store_id"]) == int(store_filter)
        ],
        "incoherent_orders": [
            r for r in red_bundle["incoherent_orders"]
            if not category_filter or str(r.get("category") or "") == category_filter
        ],
        "feature_flags": red_bundle["feature_flags"],
        "summary": red_bundle["summary"],
    })
    quarterly_validation_section = _json_safe_keys(qval_bundle)

    # RESUMEN PERIÓDICO DE 8 PUNTOS (Sec. 5)
    disc_by_level: Dict[int, Dict[str, Any]] = {}
    for dr in suggested_discounts_rows:
        lv = int(round(dr["suggested_discount_pct"]))
        bucket = disc_by_level.setdefault(lv, {"discount_pct": lv, "count": 0, "cost_value": 0.0})
        bucket["count"] += 1
        bucket["cost_value"] = round(bucket["cost_value"] + dr["cost_value"], 2)
    disc_levels_list = [disc_by_level[k] for k in sorted(disc_by_level.keys())]

    below_cost_items = [d for d in suggested_discounts_rows if d["below_cost"]]
    price_review_items = [d for d in suggested_discounts_rows if d["price_review_flag"]]
    moves_between_stores = [r for r in slow_rows if r["decision_step"] in (2, 3)]

    store_summary_table = []
    for sid in store_ids_ordered:
        st_rows = store_view_by_id.get(sid, [])
        store_summary_table.append({
            "store_id": sid,
            "store_name": stores_by_id[sid]["name"],
            "slow_total": sum(1 for r in slow_rows if r["store_id"] == sid),
            "slow_150_plus": sum(1 for r in slow_rows if r["store_id"] == sid and r["action_code"] in ("REMATE_EN_PISO", "SALE_REMATAR")),
            "return_cedis": sum(1 for r in returns_cedis_rows if r["store_id"] == sid),
            "enter_from_cedis": sum(1 for r in st_rows if r["movement"] == "Entra de CEDIS"),
            "arrive_from_store": sum(1 for r in st_rows if r["movement"] == "Llega de otra tienda"),
        })

    data_limits: List[str] = [
        "Operación 100% local en la app (la conexión y validación remota en el ERP queda pendiente para una fase posterior)."
    ]
    if valuation_mode == "costo_clave":
        data_limits.append("Valuación calculada con costo único por clave (sin renglones de costo por lote cargados en este corte).")
    elif valuation_mode == "mixto":
        data_limits.append("Valuación mixta: costo por renglón donde existe y costo maestro por clave en el resto.")
    missing_entry_cnt = sum(1 for r in slow_rows if r["days_label"] == "Más de 2 años")
    if missing_entry_cnt > 0:
        data_limits.append(f"{missing_entry_cnt} combinaciones en tienda sin fecha de entrada registrada (mostradas como 'Más de 2 años').")
    approx_set_cnt = sum(1 for r in slow_rows if r.get("is_approximate_set"))
    if approx_set_cnt > 0:
        data_limits.append(f"{approx_set_cnt} filas de sets agrupadas de forma aproximada por modelo y tela (sin número de set capturado).")
    if not any(store_wh_reliable.values()):
        data_limits.append("Parámetro 'Bodega de tienda confiable' en No: piso y bodega de tienda se suman como exhibidos y en Salas/Comedores/Recámaras solo cuenta CEDIS.")

    followup_line = (
        f"En el corte anterior ({followup['previous_cut_date']}) se sugirieron {followup['total_suggested']} movimientos: "
        f"{followup['executed']} ejecutados localmente ({followup['execution_pct']:.1f}%), {followup['accepted']} aceptados, "
        f"{followup['rejected']} rechazados y {followup['pending']} pendientes; vendieron {followup['units_sold_30d_after']} piezas en los 30 días posteriores."
        if followup["has_previous_cut"]
        else "Primer corte guardado pendiente: el seguimiento de cumplimiento y ventas a 30 días se activará a partir del siguiente corte."
    )

    conclusion_text = (
        f"El inventario activo en análisis suma {_fmt_mxn(inv_total_cost)} ({inv_total_pieces:,} piezas), con "
        f"{_fmt_mxn(slow_total_cost)} en {len(slow_rows):,} combinaciones lentas en tienda, {_fmt_mxn(unexh_total_cost)} en CEDIS sin exhibir "
        f"y {prot_bundle['summary']['protected_pieces_total']} piezas en display protegido. "
        f"Se proponen {len(moves_between_stores)} traslados entre tiendas, {len(returns_cedis_rows)} regresos a CEDIS ({sum(r['pieces'] for r in returns_cedis_rows)} piezas, {_fmt_mxn(sum(r['cost_value'] for r in returns_cedis_rows))}) y {len(incoherent_po_rows)} órdenes sin coherencia por {_fmt_mxn(po_inc_total_cost)}."
    )

    structured_summary = {
        "cut_date": as_of.isoformat(),
        "suggested_cut_type": "mensual" if as_of.day == 26 else ("quincenal" if as_of.day in (1, 16) else "manual"),
        "sections": [
            {"number": 1, "title": "Conclusión", "text": conclusion_text},
            {"number": 2, "title": "Dónde está el inventario", "locations": where_locations_list, "out_of_analysis_count": len(out_of_analysis_rows), "out_of_analysis_cost": round(sum(o["cost_value"] for o in out_of_analysis_rows), 2)},
            {"number": 3, "title": "Movimientos por tienda", "stores": store_summary_table, "returns_to_cedis": {"combinations": len(returns_cedis_rows), "pieces": sum(r["pieces"] for r in returns_cedis_rows), "cost_value": round(sum(r["cost_value"] for r in returns_cedis_rows), 2)}},
            {"number": 4, "title": "Lo que no se pidió y hay que ver", "incoherent_orders_count": len(incoherent_po_rows), "incoherent_orders_cost": po_inc_total_cost, "incoherent_orders_pieces": po_inc_total_pieces, "price_review_count": len(price_review_items)},
            {"number": 5, "title": "Descuentos sugeridos por nivel", "levels": disc_levels_list, "total_products": len(suggested_discounts_rows), "total_cost": round(sum(d["cost_value"] for d in suggested_discounts_rows), 2)},
            {"number": 6, "title": "Advertencias", "below_cost_count": len(below_cost_items), "no_discount_count": len(no_discount_rows), "price_review_count": len(price_review_items), "top_with_excess_count": len(disc_bundle["top_with_excess"])},
            {"number": 7, "title": "Seguimiento", "text": followup_line, "followup": followup, "return_indicators": list(insp_stats_by_store.values())},
            {"number": 8, "title": "Límites del dato", "limits": data_limits},
        ],
    }

    plain_lines = [
        f"1. Conclusión: {conclusion_text}",
        "2. Dónde está el inventario: " + "; ".join(f"{w['label']} {_fmt_mxn(w['cost_value'])} ({w['pieces']} pzas)" for w in where_locations_list) + ".",
        "3. Movimientos por tienda: " + "; ".join(
            f"{s['store_name']}: {s['slow_total']} lentos ({s['slow_150_plus']} remate), {s['return_cedis']} regresan a CEDIS, {s['enter_from_cedis']} entran de CEDIS, {s['arrive_from_store']} llegan de otra tienda"
            for s in store_summary_table
        ) + ".",
        f"4. Lo que no se pidió y hay que ver: {len(incoherent_po_rows)} órdenes sin coherencia ({po_inc_total_pieces} pzas por {_fmt_mxn(po_inc_total_cost)}); {len(price_review_items)} productos con 'Revisar precio'.",
        "5. Descuentos sugeridos por nivel: " + (", ".join(f"{lv['discount_pct']}%: {lv['count']} ({_fmt_mxn(lv['cost_value'])})" for lv in disc_levels_list) or "Ninguno") + ".",
        f"6. Advertencias: {len(below_cost_items)} productos quedan bajo costo; {len(no_discount_rows)} productos en 'No descontar'; {len(disc_bundle['top_with_excess'])} TOP con exceso (> {top_excess_cov:.0f}m).",
        f"7. Seguimiento: {followup_line}",
        "8. Límites del dato: " + " ".join(data_limits),
    ]
    summary_text = "\n".join(plain_lines)
    if llm_callable is not None:
        try:
            llm_out = llm_callable(structured_summary)
            if llm_out and isinstance(llm_out, str) and llm_out.strip():
                summary_text = llm_out.strip()
        except Exception:
            pass

    all_cats = sorted({p["category"] for p in products if p.get("category")})
    all_sups = sorted(
        [{"id": int(s["id"]), "name": s["name"]} for s in suppliers.values() if s.get("name")],
        key=lambda x: x["name"],
    )

    editable_params_snapshot = {
        "store_warehouse_reliable_by_store": {s["code"]: store_wh_reliable[int(s["id"])] for s in stores},
        "doc5_new_product_days": new_product_days,
        "doc5_slow_days_accessories": slow_days_acc,
        "doc5_slow_days_accessories_step2": slow_days_acc_s2,
        "doc5_slow_days_decor": slow_days_decor,
        "doc5_slow_days_furniture": slow_days_furn,
        "doc5_cycle_wait_days": cycle_wait_days,
        "doc5_cycle_step_pp": cycle_step_pp,
        "doc5_cycle_step_days": cycle_step_days,
        "doc5_cycle_max_pct": cycle_max_pct,
        "doc5_outlet_wait_days_at_max": outlet_wait_days,
        "doc5_liquidation_pct": liquidation_pct,
        "doc5_global_cap_pct": max_disc_cap,
        "doc5_exmae_cov_cap_pct": exmae_cov_cap,
        "doc5_cov_tier1_months": cov_30,
        "doc5_cov_tier2_months": cov_35,
        "doc5_cov_tier3_months": cov_40,
        "doc5_cov_tier1_pct": cov_p1,
        "doc5_cov_tier2_pct": cov_p2,
        "doc5_cov_tier3_pct": cov_p3,
        "doc5_top_excess_cov_months": top_excess_cov,
        "doc5_move_min_other_store_units_12m": move_min_sales_12m,
        "doc5_return_cedis_min_annual_units": return_cedis_min_annual,
        "doc5_incoherent_po_months": incoherent_po_cov_months,
        "doc5_casa_creata_ref_share": casa_ref_share,
        "doc5_model_sample_enabled": int(model_sample_enabled),
        "doc5_min_exhibition_piece_enabled": int(min_exh_piece_enabled),
        "inv_analysis_new_store_days": new_store_days,
        "inv_analysis_move_min_sales_12m": move_min_sales_12m,
        "inv_analysis_return_cedis_min_sales_12m": return_cedis_min_annual,
        "inv_analysis_incoherent_po_cov_months": incoherent_po_cov_months,
        "inv_analysis_no_discount_min_sales_12m": no_disc_min_sales,
        "inv_analysis_no_discount_max_cov_months": no_disc_max_cov,
        "inv_analysis_cov_disc_30_months": cov_30,
        "inv_analysis_cov_disc_35_months": cov_35,
        "inv_analysis_cov_disc_40_months": cov_40,
        "inv_analysis_min_price_cost_ratio": min_price_cost_ratio,
        "inv_analysis_max_discount_pct": max_disc_cap,
    }

    return {
        "cut_date": as_of.isoformat(),
        "is_rotation_cut": bool(is_rotation_cut),
        "is_preview": bool(param_overrides),
        "valuation_mode": valuation_mode,
        "odoo_sync_pending": True,
        "stores": [
            {
                "id": int(s["id"]),
                "code": s["code"],
                "name": s["name"],
                "format": s["format"],
                "city": s["city"],
                "age_days": store_age_days[int(s["id"])],
                "warehouse_reliable": store_wh_reliable[int(s["id"])],
            }
            for s in stores
        ],
        "filter_options": {
            "stores": [{"id": int(s["id"]), "code": s["code"], "name": s["name"]} for s in stores],
            "categories": all_cats,
            "suppliers": all_sups,
        },
        "params": editable_params_snapshot,
        "header": header_kpis,
        "summary": structured_summary,
        "summary_text": summary_text,
        "followup": followup,
        "return_indicators": {
            "current_cut": {
                "combinations": len(returns_cedis_rows),
                "pieces": sum(r["pieces"] for r in returns_cedis_rows),
                "cost_value": round(sum(r["cost_value"] for r in returns_cedis_rows), 2),
                "by_store": list(returns_by_store.values()),
            },
            "inspection_history": list(insp_stats_by_store.values()),
        },
        "protected_display": protected_display_section,
        "bed_kit_board": filtered_bed_kit_board,
        "kit_transfer_suggestions": filtered_kit_transfers,
        "display_protected": filtered_display_protected,
        "doc5_discounts": doc5_discounts_section,
        "doc5_redistribution": doc5_redistribution_section,
        "quarterly_threshold_validation": quarterly_validation_section,
        "blocks": {
            "where_is_inventory": {
                "locations": where_locations_list,
                "total_pieces": inv_total_pieces,
                "total_cost": inv_total_cost,
                "out_of_analysis_count": len(filtered_out),
                "out_of_analysis_cost": round(sum(o["cost_value"] for o in filtered_out), 2),
                "out_of_analysis": filtered_out,
                "in_cedis_revision_pieces": int(round(sum(cedis_revision_qty_by_prod.values()))),
            },
            "slow_in_stores": {
                "count": len(filtered_slow),
                "count_150_plus": sum(1 for r in filtered_slow if r["action_code"] in ("REMATE_EN_PISO", "SALE_REMATAR")),
                "moves_between_stores_count": sum(1 for r in filtered_slow if r["decision_step"] in (2, 3)),
                "returns_to_cedis_count": sum(1 for r in filtered_slow if r["movement_short"] == "Regresa a CEDIS"),
                "cost_value": round(sum(r["cost_value"] for r in filtered_slow), 2),
                "rows": filtered_slow,
            },
            "unexhibited_warehouse": {
                "count": len(filtered_unexh),
                "pieces": sum(u["cedis_pieces"] for u in filtered_unexh),
                "cost_value": round(sum(u["cost_value"] for u in filtered_unexh), 2),
                "paired_count": sum(1 for u in filtered_unexh if u["pairing_status"] == "Con pareja"),
                "paired_cost": round(sum(u["cost_value"] for u in filtered_unexh if u["pairing_status"] == "Con pareja"), 2),
                "waiting_count": sum(1 for u in filtered_unexh if u["pairing_status"] == "En espera de lugar"),
                "rows": filtered_unexh,
            },
            "winners_by_store": {
                "count": len(filtered_winners),
                "rows": filtered_winners,
            },
            "incoherent_orders": {
                "count": len(filtered_pos),
                "pieces": sum(o["incoming_qty"] for o in filtered_pos),
                "cost_value": round(sum(o["incoming_cost"] for o in filtered_pos), 2),
                "rows": filtered_pos,
            },
            "suggested_discounts": {
                "count": len(filtered_discs),
                "cost_value": round(sum(d["cost_value"] for d in filtered_discs), 2),
                "below_cost_count": sum(1 for d in filtered_discs if d["below_cost"]),
                "no_discount_count": len(filtered_no_disc),
                "new_in_evaluation_count": len(doc5_discounts_section["new_in_evaluation"]),
                "top_with_excess_count": len(doc5_discounts_section["top_with_excess"]),
                "rows": filtered_discs,
                "no_discount_rows": filtered_no_disc,
                "new_in_evaluation_rows": doc5_discounts_section["new_in_evaluation"],
                "top_with_excess_rows": doc5_discounts_section["top_with_excess"],
            },
            "protected_display": protected_display_section,
            "bed_kit_board": filtered_bed_kit_board,
            "doc5_discounts": doc5_discounts_section,
            "doc5_redistribution": doc5_redistribution_section,
            "quarterly_threshold_validation": quarterly_validation_section,
        },
        "store_views": {
            str(sid): [r for r in rows_s if _matches_filters(r, check_store=False)]
            for sid, rows_s in store_view_by_id.items()
        },
        "checklist_schema": [{"key": k, "label": lbl} for k, lbl in INSPECTION_CHECKLIST_KEYS],
    }


def save_inventory_analysis_cut(
    conn: sqlite3.Connection,
    analysis_result: Dict[str, Any],
    *,
    cut_type: str = "manual",
    created_by: str = "sistema",
    on_behalf_of: Optional[str] = None,
) -> Dict[str, Any]:
    """Persiste un corte inmutable en `inventory_analysis_cuts` y sus filas de seguimiento en `inventory_analysis_cut_items`."""
    if cut_type not in ("quincenal", "mensual", "manual"):
        cut_type = "manual"
    now = now_iso()
    cur = conn.execute(
        """
        INSERT INTO inventory_analysis_cuts (
            cut_date, cut_type, is_rotation_cut, params_json, header_json,
            summary_json, summary_text, payload_json, created_by, on_behalf_of, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            analysis_result["cut_date"],
            cut_type,
            1 if analysis_result.get("is_rotation_cut") else 0,
            json.dumps(analysis_result.get("params") or {}, ensure_ascii=False),
            json.dumps(analysis_result.get("header") or {}, ensure_ascii=False),
            json.dumps(analysis_result.get("summary") or {}, ensure_ascii=False),
            analysis_result.get("summary_text") or "",
            json.dumps(
                {
                    "valuation_mode": analysis_result.get("valuation_mode"),
                    "return_indicators": analysis_result.get("return_indicators"),
                    "protected_display_summary": (analysis_result.get("protected_display") or {}).get("summary"),
                    "doc5_discounts_summary": (analysis_result.get("doc5_discounts") or {}).get("summary"),
                    "doc5_redistribution_summary": (analysis_result.get("doc5_redistribution") or {}).get("summary"),
                    "where_is_inventory": {
                        "locations": (analysis_result.get("blocks") or {}).get("where_is_inventory", {}).get("locations", []),
                        "total_pieces": (analysis_result.get("blocks") or {}).get("where_is_inventory", {}).get("total_pieces", 0),
                        "total_cost": (analysis_result.get("blocks") or {}).get("where_is_inventory", {}).get("total_cost", 0.0),
                    },
                },
                ensure_ascii=False,
            ),
            created_by,
            on_behalf_of,
            now,
        ),
    )
    cut_id = int(cur.lastrowid)

    item_tuples: List[Tuple[Any, ...]] = []
    for sid_str, rows_s in (analysis_result.get("store_views") or {}).items():
        sid_i = int(sid_str)
        for r in rows_s:
            item_tuples.append((
                cut_id,
                "store_view",
                int(r["product_id"]),
                sid_i,
                int(r["target_store_id"]) if r.get("target_store_id") is not None else None,
                int(r["paired_product_id"]) if r.get("paired_product_id") is not None else None,
                r.get("movement") or "",
                int(r["days_no_sale"]) if r.get("days_no_sale") is not None else None,
                float(r["suggested_discount_pct"]) if r.get("suggested_discount_pct") is not None else None,
                r.get("movement_explanation") or "",
                "pendiente",
                "",
                json.dumps(
                    {
                        "sku": r.get("sku"),
                        "name": r.get("name"),
                        "movement_detail": r.get("movement_detail"),
                        "pieces": r.get("pieces", 1),
                        "set_group_key": r.get("set_group_key"),
                        "is_approximate_set": bool(r.get("is_approximate_set")),
                    },
                    ensure_ascii=False,
                ),
                now,
            ))

    if item_tuples:
        conn.executemany(
            """
            INSERT INTO inventory_analysis_cut_items (
                cut_id, block_key, product_id, store_id, target_store_id, paired_product_id,
                movement, days_no_sale, suggested_discount_pct, reason, status, status_reason,
                meta_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            item_tuples,
        )

    conn.execute(
        """
        INSERT INTO communications (comm_type, title, recipients_role, payload_json, created_by, created_at)
        VALUES ('corte_analisis_inventario', ?, 'direccion,gerente_comercial', ?, ?, ?)
        """,
        (
            f"Corte {cut_type} de Análisis de inventario ({analysis_result['cut_date']})",
            json.dumps(
                {
                    "cut_id": cut_id,
                    "cut_date": analysis_result["cut_date"],
                    "cut_type": cut_type,
                    "items_count": len(item_tuples),
                    "header": analysis_result.get("header"),
                },
                ensure_ascii=False,
            ),
            created_by,
            now,
        ),
    )

    return {
        "cut_id": cut_id,
        "cut_date": analysis_result["cut_date"],
        "cut_type": cut_type,
        "items_saved": len(item_tuples),
        "created_at": now,
    }


def ensure_periodic_cut_if_due(conn: sqlite3.Connection, *, as_of: Optional[date] = None) -> Optional[Dict[str, Any]]:
    """Genera el corte quincenal (días 1 y 16) o mensual (día 26) automáticamente si aún no existe para esa fecha."""
    as_of = as_of or get_as_of_date(conn)
    if as_of.day == 26:
        ctype = "mensual"
    elif as_of.day in (1, 16):
        ctype = "quincenal"
    else:
        return None
    exists = conn.execute(
        "SELECT id FROM inventory_analysis_cuts WHERE cut_date = ? AND cut_type = ? LIMIT 1",
        (as_of.isoformat(), ctype),
    ).fetchone()
    if exists:
        return None
    res = compute_inventory_analysis(conn, as_of=as_of)
    saved = save_inventory_analysis_cut(conn, res, cut_type=ctype, created_by="sistema_periodico")
    conn.commit()
    return saved
