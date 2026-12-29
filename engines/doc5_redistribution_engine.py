"""Motor determinista de redistribución, display protegido, kit de camas y descuentos automáticos
(DOC 5 — Complemento del 28 de diciembre de 2026).

Manda sobre Complemento 15 dic Sec. 4, 6 y 8 y sobre Complemento 22 dic Sec. 5.8.
100% determinista, 100% parametrizado desde `parameters` (cero constantes fijas de negocio,
cero LLM, cero carga de nombres o correos de clientes).

Funciones públicas principales:
- `load_doc5_context(conn, params=None, as_of=None)`
- `compute_adjusted_sales_metrics(...)`
- `compute_doc5_slow_cycle_discount(...)`
- `compute_protected_display_and_kit(conn, params=None, as_of=None, *, context=None)`
- `compute_doc5_discount_suggestions(conn, params=None, as_of=None, *, context=None, protected_display=None)`
- `compute_doc5_redistribution_plan(conn, params=None, as_of=None, *, context=None, protected_display=None, discounts=None)`
- `compute_quarterly_threshold_validation(conn, params=None, as_of=None, *, context=None)`
- `compute_doc5_full_bundle(conn, params=None, as_of=None)`
"""

from __future__ import annotations

import re
import sqlite3
import statistics
import unicodedata
from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple

from db import rows_to_dicts
from engines import (
    ParamResolver,
    compute_margin_pct,
    get_as_of_date,
    load_param_resolver,
    parse_date,
    round_discount_to_multiple_of_5,
)
from engines.category_engine import resolve_product_category
from engines.exhibition_engine import compute_allowed_stores

DAYS_PER_MONTH_EXACT = 30.44

# Familias de plazos DOC 5 Sec. 4 y 11
DOC5_ACCESSORIES_CATEGORIES = frozenset(
    {
        "accesorios decorativos",
        "accesorio decorativo",
        "accesorios",
        "cojines decorativos",
        "cojin decorativo",
        "plantas artificiales",
        "planta artificial",
        "macetas",
        "maceta",
        "decorativos mesa",
        "utensilios comedor",
    }
)
DOC5_DECOR_CATEGORIES = frozenset(
    {
        "lamparas",
        "lampara",
        "iluminacion",
        "cuadros",
        "cuadro",
        "espejos",
        "espejo",
    }
)
DOC5_FURNITURE_CATEGORIES = frozenset(
    {
        "salas",
        "comedores",
        "recamaras",
        "exterior",
        "mesas de sala",
        "auxiliares",
        "tapetes",
        "blancos",
        "oficina",
    }
)
DOC5_CEDIS_DELIVERY_CATEGORIES = frozenset({"salas", "comedores", "recamaras"})

DOC5_OUT_OF_ANALYSIS_CATEGORIES = frozenset(
    {
        "telas",
        "tela",
        "mueble especial proyecto",
        "productos bodega",
        "persianas y cortinas",
        "revestimientos de pared",
        "pisos",
        "servicios",
        "servicio",
    }
)
DOC5_OUT_OF_ANALYSIS_CREATA_CATS = frozenset({"TALLER", "SERV", "PROJECT", "SPEC", "ARCHIVADO"})
DOC5_EXCLUDED_PEAK_CLASSES = frozenset({"Proyecto", "Atípico", "Sin clasificar"})

BED_KIT_COMPONENTS: Tuple[Tuple[str, str, str], ...] = (
    ("sabanas", "Sábanas", "doc5_kit_sabanas"),
    ("duvet_funda", "Funda de duvet", "doc5_kit_duvet_funda"),
    ("relleno_duvet", "Relleno de duvet", "doc5_kit_relleno_duvet"),
    ("cubrecama", "Cubrecama", "doc5_kit_cubrecama"),
    ("almohada", "Almohada", "doc5_kit_almohada"),
    ("funda_almohada", "Funda de almohada", "doc5_kit_funda_almohada"),
)
BED_KIT_COMPONENT_LABELS: Dict[str, str] = {k: lbl for k, lbl, _ in BED_KIT_COMPONENTS}
BED_KIT_SIZES: Tuple[str, ...] = ("king", "queen_matrimonial", "individual")
BED_KIT_SIZE_LABELS: Dict[str, str] = {
    "king": "King",
    "queen_matrimonial": "Queen / Matrimonial",
    "individual": "Individual",
}

DOC5_BROAD_CATEGORY_MAP: Dict[str, str] = {
    "salas": "Salas",
    "comedores": "Comedores",
    "recamaras": "Recámaras",
    "exterior": "Exterior",
    "mesas de sala": "Mesas de sala",
    "auxiliares": "Auxiliares",
    "tapetes": "Tapetes",
    "blancos": "Blancos",
    "lamparas": "Lámparas",
    "cuadros": "Cuadros",
    "espejos": "Espejos",
    "accesorios decorativos": "Accesorios decorativos",
    "cojines decorativos": "Cojines decorativos",
    "plantas artificiales": "Plantas artificiales",
    "macetas": "Macetas",
    "oficina": "Oficina",
}

_SIZE_KING_RE = re.compile(r"\b(?:king(?:\s+size)?|k\.?\s*s\.?|200\s*x\s*200)\b", re.IGNORECASE)
_SIZE_QM_RE = re.compile(r"\b(?:queen(?:\s+size)?|matrimonial|q\.?\s*s\.?|mat\.?|150\s*x\s*190|160\s*x\s*200|135\s*x\s*190)\b", re.IGNORECASE)
_SIZE_IND_RE = re.compile(r"\b(?:individual|indiv\.?|twin|100\s*x\s*190)\b", re.IGNORECASE)


def _norm(raw: Any) -> str:
    txt = " ".join(str(raw or "").strip().split())
    if not txt:
        return ""
    decomposed = unicodedata.normalize("NFD", txt)
    no_acc = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return no_acc.lower()


def broad_category_doc5(category: Any) -> str:
    n = _norm(category)
    if n in DOC5_BROAD_CATEGORY_MAP:
        return DOC5_BROAD_CATEGORY_MAP[n]
    if "sala" in n and "mesa" not in n:
        return "Salas"
    if "comedor" in n:
        return "Comedores"
    if "recamara" in n or "cama" in n:
        return "Recámaras"
    if "mesa" in n and "sala" in n:
        return "Mesas de sala"
    if "auxiliar" in n:
        return "Auxiliares"
    if "exterior" in n:
        return "Exterior"
    if "tapete" in n:
        return "Tapetes"
    if "blanco" in n:
        return "Blancos"
    if "lampara" in n or "iluminacion" in n:
        return "Lámparas"
    if "cuadro" in n:
        return "Cuadros"
    if "espejo" in n:
        return "Espejos"
    if "cojin" in n:
        return "Cojines decorativos"
    if "planta" in n:
        return "Plantas artificiales"
    if "maceta" in n:
        return "Macetas"
    return "Accesorios decorativos"


def classify_doc5_product_family(category: Any, subcategory: Any = "") -> str:
    """Clasifica un producto en su familia de plazos DOC 5: `accessories`, `decor` o `furniture`."""
    cn = _norm(category)
    sn = _norm(subcategory)
    if cn in DOC5_ACCESSORIES_CATEGORIES or sn in DOC5_ACCESSORIES_CATEGORIES:
        return "accessories"
    if cn in DOC5_DECOR_CATEGORIES or sn in DOC5_DECOR_CATEGORIES:
        return "decor"
    if cn in DOC5_FURNITURE_CATEGORIES:
        return "furniture"
    if any(k in cn for k in ("cojin", "maceta", "planta", "accesorio", "decorativ")):
        return "accessories"
    if any(k in cn for k in ("lampara", "iluminacion", "cuadro", "espejo")):
        return "decor"
    return "furniture"


def get_doc5_family_thresholds(family: str, params: ParamResolver) -> Dict[str, Any]:
    """Devuelve plazos y descuentos iniciales configurados para la familia (`accessories`|`decor`|`furniture`)."""
    if family == "accessories":
        slow_days = int(params("doc5_slow_days_accessories", default=60) or 60)
        step1_disc = float(params("doc5_slow_disc_accessories_step1", default=20.0) or 20.0)
        step2_disc = float(params("doc5_slow_disc_accessories_step2", default=30.0) or 30.0)
        step2_days = int(params("doc5_slow_days_accessories_step2", default=90) or 90)
        return {
            "family": "accessories",
            "slow_days": slow_days,
            "step1_disc": step1_disc,
            "step2_disc": step2_disc,
            "step2_days": step2_days,
            "cycle_entry_days": step2_days,
        }
    if family == "decor":
        slow_days = int(params("doc5_slow_days_decor", default=90) or 90)
        step1_disc = float(params("doc5_slow_disc_decor_step1", default=30.0) or 30.0)
        return {
            "family": "decor",
            "slow_days": slow_days,
            "step1_disc": step1_disc,
            "step2_disc": step1_disc,
            "step2_days": slow_days,
            "cycle_entry_days": slow_days,
        }
    slow_days = int(params("doc5_slow_days_furniture", default=120) or 120)
    step1_disc = float(params("doc5_slow_disc_furniture_step1", default=30.0) or 30.0)
    return {
        "family": "furniture",
        "slow_days": slow_days,
        "step1_disc": step1_disc,
        "step2_disc": step1_disc,
        "step2_days": slow_days,
        "cycle_entry_days": slow_days,
    }


def compute_doc5_slow_cycle_discount(
    days_no_sale: int,
    family: str,
    params: ParamResolver,
    *,
    current_discount_pct: float = 0.0,
) -> Dict[str, Any]:
    """Calcula el descuento progresivo DOC 5 Sec. 4 por familia y días sin venta.

    - Accesorios: 60-89d -> 20%; >=90d -> 30%, tras 50d espera (+14d primer paso) sube +5pp/14d hasta 50% (+14d outlet).
    - Decoración: >=90d -> 30%, tras 50d espera (+14d primer paso) sube +5pp/14d hasta 50% (+14d outlet).
    - Muebles: >=120d -> 30%, tras 50d espera (170d) -> 175d sigue 30%, 184d sube a 35%, +5pp/14d hasta 50% (+14d outlet).
    """
    th = get_doc5_family_thresholds(family, params)
    wait_days = max(0, int(params("doc5_cycle_wait_days", default=50) or 50))
    step_pp = max(1.0, float(params("doc5_cycle_step_pp", default=5.0) or 5.0))
    step_days = max(1, int(params("doc5_cycle_step_days", default=14) or 14))
    max_pct = float(params("doc5_cycle_max_pct", default=50.0) or 50.0)
    outlet_wait = max(1, int(params("doc5_outlet_wait_days_at_max", default=14) or 14))
    global_cap = float(params("doc5_global_cap_pct", default=60.0) or 60.0)

    days = max(0, int(days_no_sale or 0))
    if days < th["slow_days"]:
        return {
            "discount_pct": 0.0,
            "triggered": False,
            "suggest_outlet": False,
            "stage": "below_threshold",
            "days_no_sale": days,
            "slow_days": th["slow_days"],
            "next_step_in_days": th["slow_days"] - days,
        }

    if family == "accessories" and days < th["step2_days"]:
        disc = round_discount_to_multiple_of_5(th["step1_disc"], step=5, max_cap=global_cap)
        return {
            "discount_pct": disc,
            "triggered": True,
            "suggest_outlet": False,
            "stage": "accessories_step1",
            "days_no_sale": days,
            "slow_days": th["slow_days"],
            "next_step_in_days": th["step2_days"] - days,
        }

    cycle_entry = int(th["cycle_entry_days"])
    base_30 = round_discount_to_multiple_of_5(th["step2_disc"], step=5, max_cap=global_cap)
    max_snapped = round_discount_to_multiple_of_5(max_pct, step=5, max_cap=global_cap)
    curr_snapped = round_discount_to_multiple_of_5(max(0.0, float(current_discount_pct or 0.0)), step=5, max_cap=global_cap)

    wait_end_day = cycle_entry + wait_days
    if days < wait_end_day:
        eff_disc = max(base_30, curr_snapped) if curr_snapped > base_30 else base_30
        eff_disc = min(global_cap, eff_disc)
        return {
            "discount_pct": eff_disc,
            "triggered": True,
            "suggest_outlet": False,
            "stage": "cycle_wait_30",
            "days_no_sale": days,
            "slow_days": th["slow_days"],
            "next_step_in_days": (wait_end_day + step_days) - days,
        }

    elapsed_after_wait = days - wait_end_day
    steps = elapsed_after_wait // step_days
    raw_disc = min(max_snapped, round_discount_to_multiple_of_5(base_30 + steps * step_pp, step=5, max_cap=global_cap))
    steps_to_max = max(0, int(round((max_snapped - base_30) / step_pp)))
    day_reaching_max = wait_end_day + steps_to_max * step_days
    suggest_outlet = days >= (day_reaching_max + outlet_wait)

    eff_disc = min(global_cap, max(raw_disc, curr_snapped)) if curr_snapped > raw_disc else raw_disc
    if raw_disc < max_snapped:
        next_in = step_days - (elapsed_after_wait % step_days)
    else:
        next_in = 0 if suggest_outlet else max(0, (day_reaching_max + outlet_wait) - days)

    return {
        "discount_pct": eff_disc,
        "triggered": True,
        "suggest_outlet": suggest_outlet,
        "stage": "outlet_ready" if suggest_outlet else ("cycle_max_50" if raw_disc >= max_snapped else "cycle_stepping"),
        "days_no_sale": days,
        "slow_days": th["slow_days"],
        "next_step_in_days": next_in,
    }


def is_fixed_display_product(product: Dict[str, Any], params: ParamResolver) -> bool:
    """True si el producto corresponde a display fijo en tienda (ej. lámpara colgante; en CEDIS sí se evalúa)."""
    raw_cfg = str(params("doc5_fixed_display_categories", default="lampara colgante,lámpara colgante") or "")
    tokens = [_norm(t) for t in raw_cfg.split(",") if _norm(t)]
    hay = " ".join(_norm(product.get(k)) for k in ("name", "catalog_subcategory", "category", "model_name"))
    for tok in tokens:
        if tok in hay:
            return True
    if "colgante" in hay and any(w in hay for w in ("lampara", "candil", "iluminacion")):
        return True
    return False


def normalize_kit_size(raw: Any) -> Optional[str]:
    n = _norm(raw)
    if not n:
        return None
    if n in ("king", "ks", "king size"):
        return "king"
    if n in ("queen_matrimonial", "queen", "matrimonial", "queen/matrimonial", "qs", "mat"):
        return "queen_matrimonial"
    if n in ("individual", "indiv", "twin"):
        return "individual"
    return None


def detect_bed_size(product: Dict[str, Any]) -> Optional[str]:
    """Detecta la medida de cama o componente de kit (`king`, `queen_matrimonial`, `individual` o `None`)."""
    explicit = normalize_kit_size(product.get("kit_size"))
    if explicit:
        return explicit
    hay = " ".join(str(product.get(k) or "") for k in ("name", "catalog_subcategory", "dimensions"))
    if _SIZE_KING_RE.search(hay):
        return "king"
    if _SIZE_QM_RE.search(hay):
        return "queen_matrimonial"
    if _SIZE_IND_RE.search(hay):
        return "individual"
    return None


def normalize_kit_component(raw: Any) -> Optional[str]:
    n = _norm(raw)
    if not n:
        return None
    aliases = {
        "sabanas": "sabanas",
        "sabana": "sabanas",
        "juego de sabanas": "sabanas",
        "duvet_funda": "duvet_funda",
        "funda duvet": "duvet_funda",
        "funda de duvet": "duvet_funda",
        "duvet": "duvet_funda",
        "relleno_duvet": "relleno_duvet",
        "relleno duvet": "relleno_duvet",
        "relleno de duvet": "relleno_duvet",
        "cubrecama": "cubrecama",
        "colcha": "cubrecama",
        "almohada": "almohada",
        "almohadas": "almohada",
        "funda_almohada": "funda_almohada",
        "funda almohada": "funda_almohada",
        "funda de almohada": "funda_almohada",
    }
    return aliases.get(n)


def detect_kit_component(product: Dict[str, Any]) -> Optional[str]:
    """Identifica el componente de kit de cama (cojines decorativos quedan explícitamente fuera)."""
    cat_n = _norm(product.get("category"))
    sub_n = _norm(product.get("catalog_subcategory"))
    name_n = _norm(product.get("name"))
    # Cojines decorativos explícitamente fuera del kit de camas (DOC 5 Sec. 5)
    if "cojin" in cat_n or "cojin" in sub_n or "cojin decorativo" in name_n:
        return None

    explicit = normalize_kit_component(product.get("kit_component"))
    if explicit:
        return explicit

    hay = f"{sub_n} {name_n}"
    if "funda" in hay and "almohada" in hay:
        return "funda_almohada"
    if "relleno" in hay and ("duvet" in hay or "edredon" in hay):
        return "relleno_duvet"
    if "duvet" in hay:
        return "duvet_funda"
    if "sabana" in hay:
        return "sabanas"
    if any(k in hay for k in ("cubrecama", "colcha", "coverlet")):
        return "cubrecama"
    if "almohada" in hay:
        return "almohada"
    return None


def is_bed_furniture(product: Dict[str, Any]) -> bool:
    """True si el producto es una cama exhibible en tienda (base/cama/cabecera en Recámaras, excluyendo blancos)."""
    cat_n = _norm(product.get("category"))
    if "recamara" not in cat_n and "cama" not in cat_n:
        return False
    if detect_kit_component(product) is not None:
        return False
    hay = f"{_norm(product.get('name'))} {_norm(product.get('catalog_subcategory'))}"
    if any(ex in hay for ex in ("cubrecama", "ropa de cama", "pie de cama", "buro", "comoda", "cajonera", "tocador")):
        return False
    return any(k in hay for k in ("cama", "cabecera"))


def _is_out_of_analysis_doc5(product: Dict[str, Any], creata_cat: str) -> Tuple[bool, str]:
    explicit = product.get("exhibited_and_sold_in_store")
    if explicit is not None:
        if int(explicit) == 0:
            return True, "Marcado fuera del análisis"
        return False, ""
    if creata_cat in DOC5_OUT_OF_ANALYSIS_CREATA_CATS:
        return True, f"Categoría {creata_cat} fuera del análisis operativo"
    cat_n = _norm(product.get("category"))
    if cat_n in DOC5_OUT_OF_ANALYSIS_CATEGORIES:
        return True, f"Categoría {product.get('category')} fuera del análisis"
    return False, ""


def compute_adjusted_sales_metrics(
    *,
    clean_units_12m: float,
    first_receipt_date: Optional[str],
    first_sale_date: Optional[str],
    as_of: date,
    params: ParamResolver,
    last_sale_network_date: Optional[str] = None,
    last_sale_by_store: Optional[Dict[int, Optional[str]]] = None,
    entry_date_by_store: Optional[Dict[int, Optional[str]]] = None,
    store_qty_by_store: Optional[Dict[int, float]] = None,
    cedis_qty: float = 0.0,
    incoming_qty: float = 0.0,
    protected_display_qty: float = 0.0,
    protected_display_by_store: Optional[Dict[int, float]] = None,
    category: str = "",
) -> Dict[str, Any]:
    """Calcula métricas ajustadas de venta y cobertura según DOC 5 Sec. 2 y 12.

    Fórmulas exactas:
    - `first_availability = min(first_receipt_date, first_sale_date)`
    - `months_available = clamp(days_available / 30.44, 1.0, 12.0)`
    - `adjusted_monthly_sales = clean_units_12m / months_available`
    - `is_new = days_available < doc5_new_product_days` (60d)
    - `coverage_months` excluye `protected_display`; en salas/comedores/recámaras excluye piezas en tienda.
    """
    cand_dates = [d for d in (parse_date(first_receipt_date), parse_date(first_sale_date)) if d is not None]
    first_avail_dt = min(cand_dates) if cand_dates else None
    days_available = max(0, (as_of - first_avail_dt).days) if first_avail_dt is not None else 365
    months_available = min(12.0, max(1.0, days_available / DAYS_PER_MONTH_EXACT))

    units_clean = max(0.0, float(clean_units_12m or 0.0))
    adj_monthly_raw = units_clean / months_available
    adj_monthly = round(adj_monthly_raw, 2)
    adj_monthly_1d = round(adj_monthly_raw, 1)
    annualized_sales = round(adj_monthly_raw * 12.0, 2)

    new_days_limit = int(params("doc5_new_product_days", default=60) or 60)
    is_new = bool(first_avail_dt is not None and days_available < new_days_limit)

    ls_net_dt = parse_date(last_sale_network_date)
    if ls_net_dt is not None:
        days_no_sale_network = min(max(0, (as_of - ls_net_dt).days), days_available)
    else:
        days_no_sale_network = days_available

    days_no_sale_store: Dict[int, int] = {}
    st_qty = store_qty_by_store or {}
    ls_map = last_sale_by_store or {}
    ent_map = entry_date_by_store or {}
    prot_st_map = protected_display_by_store or {}

    unprotected_store_total = 0.0
    for sid, qty in st_qty.items():
        q = max(0.0, float(qty or 0.0))
        if q <= 0:
            continue
        prot_q = max(0.0, float(prot_st_map.get(sid, 0.0) or 0.0))
        unprotected_store_total += max(0.0, q - prot_q)
        ent_dt = parse_date(ent_map.get(sid)) or first_avail_dt
        days_in_st = max(0, (as_of - ent_dt).days) if ent_dt is not None else days_available
        ls_st_dt = parse_date(ls_map.get(sid))
        if ls_st_dt is not None:
            days_no_sale_store[int(sid)] = min(max(0, (as_of - ls_st_dt).days), days_in_st)
        else:
            days_no_sale_store[int(sid)] = days_in_st

    cat_n = _norm(category)
    is_cedis_only = cat_n in DOC5_CEDIS_DELIVERY_CATEGORIES
    if is_cedis_only:
        sellable_stock = max(0.0, float(cedis_qty or 0.0))
    else:
        if protected_display_by_store is not None:
            sellable_stock = max(0.0, float(cedis_qty or 0.0) + unprotected_store_total)
        else:
            total_st = sum(max(0.0, float(v or 0.0)) for v in st_qty.values())
            sellable_stock = max(0.0, float(cedis_qty or 0.0) + total_st - max(0.0, float(protected_display_qty or 0.0)))

    inc = max(0.0, float(incoming_qty or 0.0))
    coverage_raw: Optional[float] = ((sellable_stock + inc) / adj_monthly_raw) if adj_monthly_raw > 0 else None
    coverage_months: Optional[float] = round(coverage_raw, 1) if coverage_raw is not None else None

    return {
        "first_availability_date": first_avail_dt.isoformat() if first_avail_dt else None,
        "days_available": days_available,
        "months_available": round(months_available, 2),
        "months_available_raw": months_available,
        "clean_units_12m": round(units_clean, 2),
        "adjusted_monthly_sales": adj_monthly,
        "adjusted_monthly_sales_1d": adj_monthly_1d,
        "adjusted_monthly_sales_raw": adj_monthly_raw,
        "annualized_sales": annualized_sales,
        "is_new": is_new,
        "days_no_sale_network": days_no_sale_network,
        "days_no_sale_store": days_no_sale_store,
        "sellable_stock_qty": round(sellable_stock, 2),
        "protected_display_qty": round(max(0.0, float(protected_display_qty or 0.0)), 2),
        "is_cedis_only_category": is_cedis_only,
        "coverage_months": coverage_months,
        "coverage_raw": coverage_raw,
    }


def load_doc5_context(
    conn: sqlite3.Connection,
    params: Optional[ParamResolver] = None,
    as_of: Optional[date] = None,
) -> Dict[str, Any]:
    """Carga en una sola pasada todos los insumos necesarios para DOC 5 (cero PII de clientes)."""
    as_of = as_of or get_as_of_date(conn)
    params = params or load_param_resolver(conn)
    as_of_iso = as_of.isoformat()
    cutoff_12m = (as_of - timedelta(days=365)).isoformat()
    cutoff_24m = (as_of - timedelta(days=730)).isoformat()
    cutoff_90d = (as_of - timedelta(days=90)).isoformat()

    stores = rows_to_dicts(conn.execute("SELECT * FROM stores WHERE active = 1 ORDER BY id").fetchall())
    stores_by_id = {int(s["id"]): s for s in stores}
    store_ids_ordered = [int(s["id"]) for s in stores]

    store_age_days: Dict[int, int] = {}
    pc_store_id: Optional[int] = None
    for s in stores:
        sid = int(s["id"])
        if str(s.get("code") or "").upper() == "PC":
            pc_store_id = sid
        op = parse_date(s.get("opened_date"))
        store_age_days[sid] = max(0, (as_of - op).days) if op else 9999

    locations = rows_to_dicts(conn.execute("SELECT * FROM locations WHERE active = 1").fetchall())
    locs_by_id = {int(l["id"]): l for l in locations}

    suppliers = {int(s["id"]): s for s in rows_to_dicts(conn.execute("SELECT * FROM suppliers").fetchall())}
    products = rows_to_dicts(conn.execute("SELECT * FROM products WHERE archived = 0 ORDER BY id").fetchall())
    products_by_id = {int(p["id"]): p for p in products}

    # Bodega confiable por tienda
    raw_wh_rel = params("store_warehouse_reliable_by_store", default={}) or {}
    wh_rel_by_sid: Dict[int, bool] = {}
    for s in stores:
        sid = int(s["id"])
        code = str(s.get("code") or "")
        wh_rel_by_sid[sid] = bool(raw_wh_rel.get(code, raw_wh_rel.get(str(sid), False))) if isinstance(raw_wh_rel, dict) else False

    # Excepciones de tienda por producto
    exc_by_prod: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for ex in rows_to_dicts(conn.execute("SELECT * FROM product_store_exceptions").fetchall()):
        exc_by_prod[int(ex["product_id"])].append(ex)

    # Inventario actual por ubicación
    cedis_qty: Dict[int, float] = defaultdict(float)
    cedis_cost: Dict[int, float] = defaultdict(float)
    store_qty: Dict[int, Dict[int, float]] = defaultdict(lambda: defaultdict(float))
    store_cost: Dict[int, Dict[int, float]] = defaultdict(lambda: defaultdict(float))
    outlet_qty: Dict[int, float] = defaultdict(float)
    rezagados_qty: Dict[int, float] = defaultdict(float)

    for inv in conn.execute(
        """
        SELECT ib.product_id, ib.location_id, ib.qty_physical, ib.qty_reserved
        FROM inventory_balances ib
        JOIN products p ON p.id = ib.product_id
        WHERE p.archived = 0 AND ib.qty_physical > 0
        """
    ).fetchall():
        pid = int(inv["product_id"])
        lid = int(inv["location_id"])
        loc = locs_by_id.get(lid)
        if not loc or pid not in products_by_id:
            continue
        q = max(0.0, float(inv["qty_physical"] or 0.0))
        if q <= 0:
            continue
        unit_c = float(products_by_id[pid].get("cost") or 0.0)
        ltype = loc["location_type"]
        sid = loc.get("store_id")
        if ltype in ("cedis", "cedis_revision"):
            cedis_qty[pid] += q
            cedis_cost[pid] += q * unit_c
        elif ltype == "store_floor" and sid is not None and int(sid) in stores_by_id:
            store_qty[pid][int(sid)] += q
            store_cost[pid][int(sid)] += q * unit_c
        elif ltype == "store_warehouse" and sid is not None and int(sid) in stores_by_id:
            isid = int(sid)
            if not wh_rel_by_sid.get(isid, False):
                # Bodega no confiable suma como exhibida en tienda (Complemento 15 dic Sec. 2)
                store_qty[pid][isid] += q
                store_cost[pid][isid] += q * unit_c
            else:
                cedis_qty[pid] += q
                cedis_cost[pid] += q * unit_c
        elif ltype == "outlet":
            outlet_qty[pid] += q
        elif ltype == "rezagados":
            rezagados_qty[pid] += q

    # Órdenes abiertas (en tránsito para inventario, excluyendo cliente y >90d si parámetro activo)
    ex90_enabled = bool(params("exclude_po_overdue_enabled", default=True))
    ex90_days = int(params("exclude_po_overdue_days", default=90) or 90)
    incoming_qty: Dict[int, float] = defaultdict(float)
    incoming_cost: Dict[int, float] = defaultdict(float)
    open_po_lines_by_prod: Dict[int, List[Dict[str, Any]]] = defaultdict(list)

    for pol in rows_to_dicts(
        conn.execute(
            """
            SELECT pol.id AS po_line_id, pol.po_id, pol.product_id, pol.qty_ordered, pol.qty_received,
                   pol.unit_cost, pol.is_for_customer_order, po.po_number, po.supplier_id,
                   po.order_date, po.current_promised_date, po.status AS po_status,
                   po.is_for_customer_order AS po_cust
            FROM purchase_order_lines pol
            JOIN purchase_orders po ON po.id = pol.po_id
            WHERE po.status IN ('draft', 'open', 'partial')
              AND pol.line_status IN ('open', 'partial')
            """
        ).fetchall()
    ):
        pid = int(pol["product_id"])
        if pid not in products_by_id:
            continue
        if bool(pol.get("po_cust") or pol.get("is_for_customer_order")):
            continue
        rem = max(0.0, float(pol["qty_ordered"] or 0.0) - float(pol["qty_received"] or 0.0))
        if rem <= 0:
            continue
        prom = parse_date(pol.get("current_promised_date"))
        if ex90_enabled and prom and (as_of - prom).days > ex90_days:
            continue
        uc = float(pol.get("unit_cost") or products_by_id[pid].get("cost") or 0.0)
        incoming_qty[pid] += rem
        incoming_cost[pid] += rem * uc
        open_po_lines_by_prod[pid].append(
            {
                "po_id": int(pol["po_id"]),
                "po_line_id": int(pol["po_line_id"]),
                "po_number": pol["po_number"],
                "qty_pending": int(round(rem)),
                "unit_cost": round(uc, 2),
                "expected_date": pol.get("current_promised_date"),
                "po_status": pol["po_status"],
            }
        )

    # Picos clasificados + ventas limpias (SOLO columnas operativas, NUNCA datos de clientes)
    peaks_cls = {int(r["id"]): r["classification"] for r in conn.execute("SELECT id, classification FROM sales_peaks").fetchall()}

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
        SELECT sh.product_id, sh.store_id, sh.sale_date, sh.units, sh.discount_pct,
               sh.discount_valid, sh.is_return, sh.peak_id
        FROM sales_history sh
        JOIN products p ON p.id = sh.product_id
        WHERE p.archived = 0
          AND sh.channel = 'Tienda'
          AND LOWER(COALESCE(sh.order_status, '')) != 'informativo'
        ORDER BY sh.sale_date ASC
        """
    ).fetchall():
        pid = int(sr["product_id"])
        if pid not in products_by_id:
            continue
        pk_id = sr["peak_id"]
        if pk_id is not None and peaks_cls.get(int(pk_id)) in DOC5_EXCLUDED_PEAK_CLASSES:
            continue
        raw_u = float(sr["units"] or 0.0)
        u = -abs(raw_u) if (sr["is_return"] and raw_u > 0) else raw_u
        sdate = str(sr["sale_date"] or "")[:10]
        sid = int(sr["store_id"]) if sr["store_id"] is not None else None

        if u > 0 and sdate:
            if pid not in first_sale_any or sdate < first_sale_any[pid]:
                first_sale_any[pid] = sdate
            if pid not in last_sale_any or sdate > last_sale_any[pid]:
                last_sale_any[pid] = sdate
            if sid is not None and sid in stores_by_id:
                prev_ls = last_sale_by_store[pid].get(sid)
                if prev_ls is None or sdate > prev_ls:
                    last_sale_by_store[pid][sid] = sdate

        if sdate >= cutoff_12m:
            sales_12m_total[pid] += u
            if sid is not None and sid in stores_by_id:
                sales_12m_by_store[pid][sid] += u
        if sdate >= cutoff_24m:
            sales_24m_total[pid] += u
            if sid is not None and sid in stores_by_id:
                sales_24m_by_store[pid][sid] += u
        if sdate >= cutoff_90d and u > 0 and int(sr["discount_valid"] if sr["discount_valid"] is not None else 1) == 1:
            if sr["discount_pct"] is not None:
                disc_90d_samples[pid].append(float(sr["discount_pct"]))

    # Fechas de primera recepción y última entrada por tienda (floor_display_events + floor_tenure + received POs)
    first_receipt_any: Dict[int, str] = {}
    entry_by_store: Dict[int, Dict[int, str]] = defaultdict(dict)
    for p in products:
        pid = int(p["id"])
        if p.get("first_received_date"):
            first_receipt_any[pid] = str(p["first_received_date"])[:10]

    for pr in conn.execute(
        """
        SELECT pol.product_id, MIN(COALESCE(po.received_date, po.order_date)) AS min_dt
        FROM purchase_order_lines pol
        JOIN purchase_orders po ON po.id = pol.po_id
        WHERE (po.received_date IS NOT NULL OR po.status = 'received') AND COALESCE(pol.qty_received, 0) > 0
        GROUP BY pol.product_id
        """
    ).fetchall():
        pid = int(pr["product_id"])
        dt_s = str(pr["min_dt"] or "")[:10]
        if dt_s and (pid not in first_receipt_any or dt_s < first_receipt_any[pid]):
            first_receipt_any[pid] = dt_s

    try:
        for ev in conn.execute(
            "SELECT product_id, store_id, event_type, event_date FROM floor_display_events"
        ).fetchall():
            pid = int(ev["product_id"])
            edate = str(ev["event_date"] or "")[:10]
            if not edate:
                continue
            if ev["event_type"] == "recepcion_inicial":
                if pid not in first_receipt_any or edate < first_receipt_any[pid]:
                    first_receipt_any[pid] = edate
            elif ev["event_type"] == "entrada_piso" and ev["store_id"] is not None:
                sid = int(ev["store_id"])
                prev = entry_by_store[pid].get(sid)
                if prev is None or edate > prev:
                    entry_by_store[pid][sid] = edate
    except sqlite3.OperationalError:
        pass

    try:
        for tr in conn.execute(
            "SELECT product_id, store_id, first_exhibition_date, current_streak_start_date FROM floor_tenure"
        ).fetchall():
            pid = int(tr["product_id"])
            sid = int(tr["store_id"])
            fdt = str(tr["first_exhibition_date"] or "")[:10]
            sdt = str(tr["current_streak_start_date"] or fdt)[:10]
            if fdt and (pid not in first_receipt_any or fdt < first_receipt_any[pid]):
                first_receipt_any[pid] = fdt
            if sdt:
                prev = entry_by_store[pid].get(sid)
                if prev is None or sdt > prev:
                    entry_by_store[pid][sid] = sdt
    except sqlite3.OperationalError:
        pass

    # Cooldowns activos Sec. 14
    cooldown_same_store: Set[Tuple[int, int]] = set()
    cooldown_almacen_60d: Set[int] = set()
    try:
        for cd in conn.execute(
            "SELECT product_id, store_id, cooldown_kind FROM movement_cooldowns WHERE until_date >= ?",
            (as_of_iso,),
        ).fetchall():
            pid_c = int(cd["product_id"])
            if cd["cooldown_kind"] == "resuggest_store_90d" and cd["store_id"] is not None:
                cooldown_same_store.add((pid_c, int(cd["store_id"])))
            elif cd["cooldown_kind"] == "almacen_sin_exhibir_60d":
                cooldown_almacen_60d.add(pid_c)
    except sqlite3.OperationalError:
        pass

    # Ventas 24m por modelo y categoría amplia (para tienda ideal)
    model_sales_24m_by_store: Dict[str, Dict[int, float]] = defaultdict(lambda: defaultdict(float))
    cat_sales_24m_by_store: Dict[str, Dict[int, float]] = defaultdict(lambda: defaultdict(float))
    for p in products:
        pid = int(p["id"])
        mu = str(p.get("model_name") or "").strip().upper()
        bc = broad_category_doc5(p.get("category"))
        for sid, u24 in sales_24m_by_store.get(pid, {}).items():
            if u24 > 0:
                cat_sales_24m_by_store[bc][sid] += u24
                if mu:
                    model_sales_24m_by_store[mu][sid] += u24

    # Tiendas permitidas por producto
    allowed_stores_by_prod: Dict[int, List[int]] = {}
    for p in products:
        pid = int(p["id"])
        amap = compute_allowed_stores(p, stores, exc_by_prod.get(pid, []), as_of)
        allowed_ids = [sid for sid in store_ids_ordered if (amap.get(sid) or {}).get("allowed")]
        if not allowed_ids:
            excl = {int(ex["store_id"]) for ex in exc_by_prod.get(pid, []) if ex.get("exception_type") == "exclude"}
            allowed_ids = [sid for sid in store_ids_ordered if sid not in excl]
        allowed_stores_by_prod[pid] = allowed_ids

    return {
        "as_of": as_of,
        "params": params,
        "stores": stores,
        "stores_by_id": stores_by_id,
        "store_ids_ordered": store_ids_ordered,
        "store_age_days": store_age_days,
        "pc_store_id": pc_store_id,
        "suppliers": suppliers,
        "products": products,
        "products_by_id": products_by_id,
        "cedis_qty": cedis_qty,
        "cedis_cost": cedis_cost,
        "store_qty": store_qty,
        "store_cost": store_cost,
        "outlet_qty": outlet_qty,
        "rezagados_qty": rezagados_qty,
        "incoming_qty": incoming_qty,
        "incoming_cost": incoming_cost,
        "open_po_lines_by_prod": open_po_lines_by_prod,
        "sales_12m_total": sales_12m_total,
        "sales_24m_total": sales_24m_total,
        "sales_12m_by_store": sales_12m_by_store,
        "sales_24m_by_store": sales_24m_by_store,
        "first_sale_any": first_sale_any,
        "last_sale_any": last_sale_any,
        "last_sale_by_store": last_sale_by_store,
        "disc_90d_samples": disc_90d_samples,
        "first_receipt_any": first_receipt_any,
        "entry_by_store": entry_by_store,
        "cooldown_same_store": cooldown_same_store,
        "cooldown_almacen_60d": cooldown_almacen_60d,
        "model_sales_24m_by_store": model_sales_24m_by_store,
        "cat_sales_24m_by_store": cat_sales_24m_by_store,
        "allowed_stores_by_prod": allowed_stores_by_prod,
    }


def compute_protected_display_and_kit(
    conn: sqlite3.Connection,
    params: Optional[ParamResolver] = None,
    as_of: Optional[date] = None,
    *,
    context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Calcula display protegido (kit de camas por tienda/medida + display fijo en tienda) y tablero de traslados.

    Reglas DOC 5 Sec. 5:
    - Kit por cama exhibida (`sabanas=1`, `duvet_funda=1`, `relleno_duvet=1`, `cubrecama=1`, `almohada=2`, `funda_almohada=2`).
    - Cojines decorativos explícitamente fuera del kit.
    - Prioridad de asignación: piezas vigentes en la tienda ordenadas por mayor venta 12m en esa tienda;
      productos sin medida (`kit_size=None`) cubren faltantes de cualquier medida.
    - Faltantes se cubren primero desde CEDIS, luego trasladando excedentes de otra tienda antes de compra.
    - Lámparas colgantes en tienda son display fijo (en CEDIS sí se evalúan normalmente).
    """
    ctx = context or load_doc5_context(conn, params=params, as_of=as_of)
    params = ctx["params"]
    stores_by_id = ctx["stores_by_id"]
    store_ids_ordered = ctx["store_ids_ordered"]
    products = ctx["products"]
    products_by_id = ctx["products_by_id"]
    store_qty = ctx["store_qty"]
    cedis_qty = ctx["cedis_qty"]
    sales_12m_by_store = ctx["sales_12m_by_store"]
    sales_12m_total = ctx["sales_12m_total"]

    # 1. Contar camas exhibidas por tienda y medida
    beds_by_store_size: Dict[int, Dict[str, int]] = {
        sid: {sz: 0 for sz in BED_KIT_SIZES} for sid in store_ids_ordered
    }
    for p in products:
        pid = int(p["id"])
        if not is_bed_furniture(p):
            continue
        sz = detect_bed_size(p) or "king"
        for sid in store_ids_ordered:
            q = int(round(store_qty.get(pid, {}).get(sid, 0.0)))
            if q > 0:
                beds_by_store_size[sid][sz] += q

    # 2. Indexar productos del kit de camas por (componente, medida)
    kit_prods_by_comp_size: Dict[Tuple[str, Optional[str]], List[int]] = defaultdict(list)
    kit_meta_by_pid: Dict[int, Tuple[str, Optional[str]]] = {}
    for p in products:
        pid = int(p["id"])
        comp = detect_kit_component(p)
        if not comp:
            continue
        sz = detect_bed_size(p)
        kit_prods_by_comp_size[(comp, sz)].append(pid)
        kit_meta_by_pid[pid] = (comp, sz)

    per_bed_qty_by_comp = {
        comp: max(0, int(params(pkey, default=1) or 0))
        for comp, _, pkey in BED_KIT_COMPONENTS
    }

    # 3. Asignar piezas protegidas del kit por (tienda, componente, medida)
    protected_by_prod_store: Dict[Tuple[int, int], float] = defaultdict(float)
    protected_reason_by_prod_store: Dict[Tuple[int, int], Dict[str, Any]] = {}
    # Disponible remanente en cada tienda (sin asignar a otra medida todavía)
    remaining_store_stock: Dict[Tuple[int, int], int] = {
        (pid, sid): int(round(store_qty.get(pid, {}).get(sid, 0.0)))
        for pid in kit_meta_by_pid
        for sid in store_ids_ordered
        if int(round(store_qty.get(pid, {}).get(sid, 0.0))) > 0
    }
    remaining_cedis_stock: Dict[int, int] = {
        pid: int(round(cedis_qty.get(pid, 0.0)))
        for pid in kit_meta_by_pid
        if int(round(cedis_qty.get(pid, 0.0))) > 0
    }

    board_entries: List[Dict[str, Any]] = []
    shortage_queue: List[Dict[str, Any]] = []

    for sid in store_ids_ordered:
        st_name = stores_by_id[sid]["name"]
        st_code = stores_by_id[sid]["code"]
        for comp, comp_label, _ in BED_KIT_COMPONENTS:
            per_bed = per_bed_qty_by_comp[comp]
            for sz in BED_KIT_SIZES:
                beds_n = beds_by_store_size[sid][sz]
                req_qty = beds_n * per_bed
                assigned_exact = 0
                assigned_sizeless = 0

                if req_qty > 0:
                    # Prioridad 1: vigentes en tienda con medida exacta, ordenados por mayor venta 12m en esa tienda
                    exact_cands = sorted(
                        [pid for pid in kit_prods_by_comp_size.get((comp, sz), []) if remaining_store_stock.get((pid, sid), 0) > 0],
                        key=lambda pid: (-sales_12m_by_store.get(pid, {}).get(sid, 0.0), -sales_12m_total.get(pid, 0.0), pid),
                    )
                    need = req_qty
                    for pid in exact_cands:
                        if need <= 0:
                            break
                        avail = remaining_store_stock[(pid, sid)]
                        take = min(avail, need)
                        if take > 0:
                            remaining_store_stock[(pid, sid)] -= take
                            protected_by_prod_store[(pid, sid)] += take
                            protected_reason_by_prod_store[(pid, sid)] = {
                                "protected_type": "kit_cama",
                                "kit_component": comp,
                                "kit_size": sz,
                                "reason": f"Kit de cama ({comp_label} {BED_KIT_SIZE_LABELS[sz]}) en {st_name}",
                            }
                            assigned_exact += take
                            need -= take

                    # Prioridad 2: productos del mismo componente SIN medida cubren faltante
                    if need > 0:
                        sizeless_cands = sorted(
                            [pid for pid in kit_prods_by_comp_size.get((comp, None), []) if remaining_store_stock.get((pid, sid), 0) > 0],
                            key=lambda pid: (-sales_12m_by_store.get(pid, {}).get(sid, 0.0), -sales_12m_total.get(pid, 0.0), pid),
                        )
                        for pid in sizeless_cands:
                            if need <= 0:
                                break
                            avail = remaining_store_stock[(pid, sid)]
                            take = min(avail, need)
                            if take > 0:
                                remaining_store_stock[(pid, sid)] -= take
                                protected_by_prod_store[(pid, sid)] += take
                                protected_reason_by_prod_store[(pid, sid)] = {
                                    "protected_type": "kit_cama",
                                    "kit_component": comp,
                                    "kit_size": sz,
                                    "reason": f"Kit de cama sin medida cubriendo {comp_label} {BED_KIT_SIZE_LABELS[sz]} en {st_name}",
                                }
                                assigned_sizeless += take
                                need -= take

                covered = assigned_exact + assigned_sizeless
                shortage = max(0, req_qty - covered)
                entry = {
                    "store_id": sid,
                    "store_code": st_code,
                    "store_name": st_name,
                    "kit_component": comp,
                    "kit_component_label": comp_label,
                    "kit_size": sz,
                    "kit_size_label": BED_KIT_SIZE_LABELS[sz],
                    "beds_exhibited": beds_n,
                    "per_bed_qty": per_bed,
                    "required_qty": req_qty,
                    "assigned_exact_qty": assigned_exact,
                    "assigned_sizeless_qty": assigned_sizeless,
                    "covered_qty": covered,
                    "shortage_qty": shortage,
                    "surplus_in_store_qty": 0,  # completado abajo
                    "cedis_available_qty": 0,   # completado abajo
                    "replenishment_plan": [],
                }
                board_entries.append(entry)
                if shortage > 0:
                    shortage_queue.append(entry)

    # Calcular excedentes por (tienda, comp, size) y CEDIS disponible
    for entry in board_entries:
        sid = entry["store_id"]
        comp = entry["kit_component"]
        sz = entry["kit_size"]
        surplus_exact = sum(remaining_store_stock.get((pid, sid), 0) for pid in kit_prods_by_comp_size.get((comp, sz), []))
        cedis_avail = sum(remaining_cedis_stock.get(pid, 0) for pid in kit_prods_by_comp_size.get((comp, sz), [])) + sum(
            remaining_cedis_stock.get(pid, 0) for pid in kit_prods_by_comp_size.get((comp, None), [])
        )
        entry["surplus_in_store_qty"] = surplus_exact
        entry["cedis_available_qty"] = cedis_avail

    # 4. Resolver faltantes del kit: CEDIS -> excedente otra tienda (traslado) -> compra
    transfer_suggestions: List[Dict[str, Any]] = []
    cedis_pool = dict(remaining_cedis_stock)
    store_surplus_pool = dict(remaining_store_stock)

    for entry in shortage_queue:
        dst_sid = entry["store_id"]
        dst_name = entry["store_name"]
        comp = entry["kit_component"]
        comp_label = entry["kit_component_label"]
        sz = entry["kit_size"]
        need = int(entry["shortage_qty"])

        # Paso A: CEDIS (medida exacta -> sin medida)
        for cand_sz in (sz, None):
            cands = sorted(
                [pid for pid in kit_prods_by_comp_size.get((comp, cand_sz), []) if cedis_pool.get(pid, 0) > 0],
                key=lambda pid: (-sales_12m_by_store.get(pid, {}).get(dst_sid, 0.0), -sales_12m_total.get(pid, 0.0), pid),
            )
            for pid in cands:
                if need <= 0:
                    break
                take = min(cedis_pool[pid], need)
                if take > 0:
                    cedis_pool[pid] -= take
                    need -= take
                    p = products_by_id[pid]
                    sugg = {
                        "action": "traer_cedis",
                        "priority": 1,
                        "product_id": pid,
                        "sku": p["sku"],
                        "name": p["name"],
                        "kit_component": comp,
                        "kit_component_label": comp_label,
                        "kit_size": sz,
                        "from_store_id": None,
                        "from_location": "CEDIS",
                        "to_store_id": dst_sid,
                        "to_store_name": dst_name,
                        "qty": take,
                        "reason": f"Cubrir faltante de {comp_label} ({BED_KIT_SIZE_LABELS[sz]}) en {dst_name} desde CEDIS.",
                    }
                    entry["replenishment_plan"].append(sugg)
                    transfer_suggestions.append(sugg)

        # Paso B: Excedente en otra tienda (traslado antes de compra)
        if need > 0:
            for cand_sz in (sz, None):
                donor_pairs = []
                for src_sid in store_ids_ordered:
                    if src_sid == dst_sid:
                        continue
                    for pid in kit_prods_by_comp_size.get((comp, cand_sz), []):
                        sur = store_surplus_pool.get((pid, src_sid), 0)
                        if sur > 0:
                            donor_pairs.append((pid, src_sid, sur))
                donor_pairs.sort(key=lambda x: (-x[2], sales_12m_by_store.get(x[0], {}).get(x[1], 0.0), x[0], x[1]))
                for pid, src_sid, _ in donor_pairs:
                    if need <= 0:
                        break
                    avail = store_surplus_pool.get((pid, src_sid), 0)
                    take = min(avail, need)
                    if take > 0:
                        store_surplus_pool[(pid, src_sid)] -= take
                        need -= take
                        p = products_by_id[pid]
                        src_name = stores_by_id[src_sid]["name"]
                        sugg = {
                            "action": "traslado_tienda",
                            "priority": 2,
                            "product_id": pid,
                            "sku": p["sku"],
                            "name": p["name"],
                            "kit_component": comp,
                            "kit_component_label": comp_label,
                            "kit_size": sz,
                            "from_store_id": src_sid,
                            "from_location": src_name,
                            "to_store_id": dst_sid,
                            "to_store_name": dst_name,
                            "qty": take,
                            "reason": f"Trasladar excedente de {src_name} a {dst_name} antes de comprar ({comp_label} {BED_KIT_SIZE_LABELS[sz]}).",
                        }
                        entry["replenishment_plan"].append(sugg)
                        transfer_suggestions.append(sugg)

        # Paso C: Compra solo por remanente
        if need > 0:
            sugg = {
                "action": "comprar",
                "priority": 3,
                "product_id": None,
                "sku": "",
                "name": f"{comp_label} ({BED_KIT_SIZE_LABELS[sz]})",
                "kit_component": comp,
                "kit_component_label": comp_label,
                "kit_size": sz,
                "from_store_id": None,
                "from_location": "Compra proveedor",
                "to_store_id": dst_sid,
                "to_store_name": dst_name,
                "qty": need,
                "reason": f"Sin existencia en CEDIS ni excedente en tiendas para cubrir {need} pza(s) de {comp_label} ({BED_KIT_SIZE_LABELS[sz]}) en {dst_name}.",
            }
            entry["replenishment_plan"].append(sugg)
            transfer_suggestions.append(sugg)

    # 5. Display fijo en tienda (ej. lámparas colgantes; en CEDIS sí se evalúan normalmente)
    for p in products:
        pid = int(p["id"])
        if not is_fixed_display_product(p, params):
            continue
        for sid in store_ids_ordered:
            sq = float(store_qty.get(pid, {}).get(sid, 0.0))
            if sq <= 0:
                continue
            protected_by_prod_store[(pid, sid)] = max(protected_by_prod_store.get((pid, sid), 0.0), sq)
            protected_reason_by_prod_store[(pid, sid)] = {
                "protected_type": "display_fijo",
                "kit_component": None,
                "kit_size": None,
                "reason": f"Display fijo en {stores_by_id[sid]['name']} (en CEDIS sí se evalúa)",
            }

    # 6. Consolidar hoja `display_protected`
    protected_by_prod: Dict[int, float] = defaultdict(float)
    display_protected_rows: List[Dict[str, Any]] = []
    for (pid, sid), pq in sorted(protected_by_prod_store.items()):
        if pq <= 0:
            continue
        protected_by_prod[pid] += pq
        p = products_by_id[pid]
        tot_st = float(store_qty.get(pid, {}).get(sid, 0.0))
        meta = protected_reason_by_prod_store.get((pid, sid), {})
        display_protected_rows.append(
            {
                "product_id": pid,
                "sku": p["sku"],
                "name": p["name"],
                "category": p["category"],
                "store_id": sid,
                "store_code": stores_by_id[sid]["code"],
                "store_name": stores_by_id[sid]["name"],
                "protected_type": meta.get("protected_type", "kit_cama"),
                "kit_component": meta.get("kit_component"),
                "kit_component_label": BED_KIT_COMPONENT_LABELS.get(meta.get("kit_component") or "", ""),
                "kit_size": meta.get("kit_size"),
                "kit_size_label": BED_KIT_SIZE_LABELS.get(meta.get("kit_size") or "", ""),
                "total_store_qty": int(round(tot_st)),
                "protected_qty": int(round(pq)),
                "unprotected_store_qty": max(0, int(round(tot_st - pq))),
                "cedis_qty": int(round(cedis_qty.get(pid, 0.0))),
                "reason": meta.get("reason", "Display protegido"),
            }
        )

    return {
        "protected_qty_by_prod_store": dict(protected_by_prod_store),
        "protected_qty_by_prod": dict(protected_by_prod),
        "beds_by_store_size": beds_by_store_size,
        "bed_kit_board": board_entries,
        "kit_transfer_suggestions": transfer_suggestions,
        "display_protected": display_protected_rows,
        "replenishment_policy": "CEDIS -> excedente otra tienda -> compra",
        "summary": {
            "total_beds_exhibited": sum(sum(sz_map.values()) for sz_map in beds_by_store_size.values()),
            "protected_rows_count": len(display_protected_rows),
            "protected_pieces_total": int(round(sum(protected_by_prod.values()))),
            "kit_shortage_total": sum(e["shortage_qty"] for e in board_entries),
            "kit_transfers_count": sum(1 for t in transfer_suggestions if t["action"] == "traslado_tienda"),
            "kit_from_cedis_count": sum(1 for t in transfer_suggestions if t["action"] == "traer_cedis"),
            "kit_buy_count": sum(1 for t in transfer_suggestions if t["action"] == "comprar"),
        },
    }


def compute_doc5_discount_suggestions(
    conn: sqlite3.Connection,
    params: Optional[ParamResolver] = None,
    as_of: Optional[date] = None,
    *,
    context: Optional[Dict[str, Any]] = None,
    protected_display: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Ejecuta la cascada exacta de 14 pasos de descuentos automáticos DOC 5 Sec. 6.

    Reglas clave:
    - Usa `products.list_price` (nunca kardex).
    - Sin piso de margen: nunca frena el descuento por margen bajo; marca `below_cost=True`.
    - Siempre múltiplos de 5, tope global 60%; conserva mediana 90d redondeada a 5 si es mayor.
    - `EXMAE` topado a 35% únicamente en las reglas de cobertura (pasos 11-13).
    - `TOP`: 0% descuento, con alerta en `top_with_excess` si cobertura > 8 meses.
    - +14d en 50% marca `suggest_outlet=True`.
    """
    ctx = context or load_doc5_context(conn, params=params, as_of=as_of)
    prot = protected_display or compute_protected_display_and_kit(conn, context=ctx)
    params = ctx["params"]
    as_of = ctx["as_of"]

    liquidation_pct = float(params("doc5_liquidation_pct", default=55.0) or 55.0)
    global_cap = float(params("doc5_global_cap_pct", default=60.0) or 60.0)
    exmae_cov_cap = float(params("doc5_exmae_cov_cap_pct", default=35.0) or 35.0)
    cov_t1 = float(params("doc5_cov_tier1_months", default=4.0) or 4.0)
    cov_t2 = float(params("doc5_cov_tier2_months", default=8.0) or 8.0)
    cov_t3 = float(params("doc5_cov_tier3_months", default=12.0) or 12.0)
    cov_p1 = float(params("doc5_cov_tier1_pct", default=30.0) or 30.0)
    cov_p2 = float(params("doc5_cov_tier2_pct", default=35.0) or 35.0)
    cov_p3 = float(params("doc5_cov_tier3_pct", default=40.0) or 40.0)
    top_excess_cov = float(params("doc5_top_excess_cov_months", default=8.0) or 8.0)
    no_disc_min_sales = int(params("inv_analysis_no_discount_min_sales_12m", default=6) or 6)
    no_disc_max_cov = float(params("inv_analysis_no_discount_max_cov_months", default=2.0) or 2.0)
    min_price_cost_ratio = float(params("inv_analysis_min_price_cost_ratio", default=1.2) or 1.2)

    prot_by_ps = prot["protected_qty_by_prod_store"]
    prot_by_p = prot["protected_qty_by_prod"]

    by_product: Dict[int, Dict[str, Any]] = {}
    discounts_by_product: List[Dict[str, Any]] = []
    new_in_evaluation: List[Dict[str, Any]] = []
    no_discount: List[Dict[str, Any]] = []
    top_with_excess: List[Dict[str, Any]] = []
    out_of_analysis: List[Dict[str, Any]] = []

    for p in ctx["products"]:
        pid = int(p["id"])
        cedis_q = float(ctx["cedis_qty"].get(pid, 0.0))
        st_map = dict(ctx["store_qty"].get(pid, {}))
        outlet_q = float(ctx["outlet_qty"].get(pid, 0.0))
        rez_q = float(ctx["rezagados_qty"].get(pid, 0.0))
        total_stock = cedis_q + sum(st_map.values()) + outlet_q + rez_q
        if total_stock <= 0:
            continue

        creata_cat = resolve_product_category(p)
        sup_name = (ctx["suppliers"].get(int(p["supplier_id"])) or {}).get("name", "") if p.get("supplier_id") else ""
        prot_st_map = {sid: float(prot_by_ps.get((pid, sid), 0.0)) for sid in st_map}
        prot_total = float(prot_by_p.get(pid, 0.0))
        unprot_store = sum(max(0.0, q - prot_st_map.get(sid, 0.0)) for sid, q in st_map.items())
        evaluatable_qty = cedis_q + unprot_store + outlet_q + rez_q

        # Paso 1: Fuera del análisis
        out_flag, out_reason = _is_out_of_analysis_doc5(p, creata_cat)
        if out_flag:
            out_of_analysis.append(
                {
                    "product_id": pid,
                    "sku": p["sku"],
                    "name": p["name"],
                    "category": p["category"],
                    "creata_category": creata_cat,
                    "supplier_name": sup_name,
                    "pieces": int(round(total_stock)),
                    "cost_value": round(total_stock * float(p.get("cost") or 0.0), 2),
                    "reason": out_reason,
                }
            )
            continue

        s12 = float(ctx["sales_12m_total"].get(pid, 0.0))
        s24 = float(ctx["sales_24m_total"].get(pid, 0.0))
        inc_q = float(ctx["incoming_qty"].get(pid, 0.0))

        metrics = compute_adjusted_sales_metrics(
            clean_units_12m=s12,
            first_receipt_date=ctx["first_receipt_any"].get(pid),
            first_sale_date=ctx["first_sale_any"].get(pid),
            as_of=as_of,
            params=params,
            last_sale_network_date=ctx["last_sale_any"].get(pid),
            last_sale_by_store=ctx["last_sale_by_store"].get(pid),
            entry_date_by_store=ctx["entry_by_store"].get(pid),
            store_qty_by_store=st_map,
            cedis_qty=cedis_q,
            incoming_qty=inc_q,
            protected_display_qty=prot_total,
            protected_display_by_store=prot_st_map,
            category=str(p.get("category") or ""),
        )

        family = classify_doc5_product_family(p.get("category"), p.get("catalog_subcategory"))
        samples_90 = ctx["disc_90d_samples"].get(pid) or []
        if samples_90:
            curr_disc_5 = round_discount_to_multiple_of_5(statistics.median(samples_90), step=5, max_cap=global_cap)
        else:
            curr_disc_5 = round_discount_to_multiple_of_5(float(p.get("current_discount_pct") or 0.0), step=5, max_cap=global_cap)

        list_price = float(p.get("list_price") or 0.0)
        unit_cost = float(p.get("cost") or 0.0)
        price_review_flag = (list_price <= 0.0) or (unit_cost > 0.0 and list_price < min_price_cost_ratio * unit_cost)
        cov_m = metrics["coverage_months"]
        days_net = metrics["days_no_sale_network"]
        max_store_days = max(metrics["days_no_sale_store"].values(), default=0)
        is_descon = creata_cat == "DESCON" or (p.get("status") in ("Baja", "Rezagado", "Outlet", "Sustituto"))

        sug_disc = 0.0
        rule_step = 14
        rule_code = "rotacion_sana"
        reason = "Rotación sana"
        suggest_outlet = False
        exmae_capped = False
        top_excess_alert = False

        # Paso 2: 100% Display protegido (sin piezas libres en tienda ni en CEDIS)
        if evaluatable_qty <= 0 and prot_total > 0:
            rule_step = 2
            rule_code = "display_protected"
            sug_disc = 0.0
            reason = "100% protegido como display (kit de camas o display fijo)"
        # Paso 3: Nuevo en evaluación (< 60 días desde primera disponibilidad)
        elif metrics["is_new"] or (creata_cat == "NEW" and metrics["days_available"] < int(params("doc5_new_product_days", default=60) or 60)):
            rule_step = 3
            rule_code = "new_in_evaluation"
            sug_disc = 0.0
            reason = f"Nuevo en evaluación ({metrics['days_available']} días < {int(params('doc5_new_product_days', default=60))}d): sin descuento"
        # Paso 4: TOP (sin descuento; alerta si cobertura > 8 meses)
        elif creata_cat == "TOP":
            rule_step = 4
            rule_code = "top_protected"
            sug_disc = 0.0
            if cov_m is not None and cov_m > top_excess_cov:
                top_excess_alert = True
                reason = f"TOP sin descuento — ALERTA exceso de cobertura ({cov_m:.1f}m > {top_excess_cov:.0f}m)"
            else:
                reason = "Producto TOP: excluido de descuento automático"
        # Paso 5: DESCON sin venta en 12 meses -> 55% liquidación
        elif is_descon and s12 <= 0:
            rule_step = 5
            rule_code = "descon_liquidation"
            sug_disc = liquidation_pct
            suggest_outlet = True
            reason = f"Descontinuado sin venta en 12 meses: liquidación {int(liquidation_pct)}%"
        # Paso 6: Sin venta en 24 meses (edad >= 365d) -> 55% liquidación
        elif s24 <= 0 and metrics["days_available"] >= 365:
            rule_step = 6
            rule_code = "no_sale_24m_liquidation"
            sug_disc = liquidation_pct
            suggest_outlet = True
            reason = f"Sin venta en 24 meses ({metrics['days_available']} días): liquidación {int(liquidation_pct)}%"
        # Paso 7: Sin venta en 12 meses y alcanzó plazo lento de su familia -> ciclo DOC 5 Sec. 4
        elif s12 <= 0 and days_net >= get_doc5_family_thresholds(family, params)["slow_days"]:
            rule_step = 7
            rule_code = "no_sale_12m_cycle"
            cyc = compute_doc5_slow_cycle_discount(days_net, family, params, current_discount_pct=curr_disc_5)
            sug_disc = cyc["discount_pct"]
            suggest_outlet = bool(cyc["suggest_outlet"])
            reason = f"Sin venta en 12m ({days_net}d, familia {family}): ciclo automático {int(sug_disc)}%" + (
                " — sugerir outlet" if suggest_outlet else ""
            )
        # Paso 8: DESCON con venta en 12 meses -> ciclo progresivo desde 30%
        elif is_descon:
            rule_step = 8
            rule_code = "descon_with_sales_cycle"
            rez_dt = parse_date(p.get("rezagado_start_date"))
            days_in_desc = max(0, (as_of - rez_dt).days) if rez_dt else days_net
            th_f = get_doc5_family_thresholds(family, params)
            # Asegura al menos inicio en 30% (cycle_entry_days + días en DESCON)
            eff_days = max(th_f["cycle_entry_days"] + days_in_desc, days_net)
            cyc = compute_doc5_slow_cycle_discount(eff_days, family, params, current_discount_pct=curr_disc_5)
            sug_disc = max(30.0, cyc["discount_pct"])
            suggest_outlet = bool(cyc["suggest_outlet"])
            reason = f"DESCON con venta ({int(round(s12))} pzas/12m): ciclo {int(sug_disc)}%" + (
                " — sugerir outlet" if suggest_outlet else ""
            )
        # Paso 9: Lento en tienda (>= plazo de familia en alguna tienda) con baja rotación / cobertura > tramo 1
        elif max_store_days >= get_doc5_family_thresholds(family, params)["slow_days"] and (
            cov_m is None or cov_m > cov_t1
        ):
            rule_step = 9
            rule_code = "slow_in_store_cycle"
            cyc = compute_doc5_slow_cycle_discount(max_store_days, family, params, current_discount_pct=curr_disc_5)
            sug_disc = cyc["discount_pct"]
            suggest_outlet = bool(cyc["suggest_outlet"])
            reason = f"Lento en tienda ({max_store_days}d sin venta, familia {family}): ciclo {int(sug_disc)}%" + (
                " — sugerir outlet" if suggest_outlet else ""
            )
        # Paso 10: Sin venta en 12m pero aún debajo del plazo lento de su familia -> 0% (esperar plazo)
        elif s12 <= 0:
            rule_step = 10
            rule_code = "no_sale_below_slow_threshold"
            sug_disc = 0.0
            reason = f"Sin venta ({days_net}d < plazo {get_doc5_family_thresholds(family, params)['slow_days']}d de {family}): exhibir antes de descontar"
        # Paso 11: Cobertura > 12 meses -> 40% (EXMAE tope 35%)
        elif cov_m is not None and cov_m > cov_t3:
            rule_step = 11
            rule_code = "coverage_tier3"
            sug_disc = cov_p3
            reason = f"Cobertura {cov_m:.1f}m (> {cov_t3:.0f}m)"
            if creata_cat == "EXMAE" and sug_disc > exmae_cov_cap:
                sug_disc = exmae_cov_cap
                exmae_capped = True
                reason += f" — tope EXMAE {int(exmae_cov_cap)}%"
        # Paso 12: Cobertura > 8 meses -> 35% (EXMAE tope 35%)
        elif cov_m is not None and cov_m > cov_t2:
            rule_step = 12
            rule_code = "coverage_tier2"
            sug_disc = cov_p2
            reason = f"Cobertura {cov_m:.1f}m (> {cov_t2:.0f}m)"
            if creata_cat == "EXMAE" and sug_disc > exmae_cov_cap:
                sug_disc = exmae_cov_cap
                exmae_capped = True
                reason += f" — tope EXMAE {int(exmae_cov_cap)}%"
        # Paso 13: Cobertura > 4 meses -> 30% (EXMAE tope 35%)
        elif cov_m is not None and cov_m > cov_t1:
            rule_step = 13
            rule_code = "coverage_tier1"
            sug_disc = cov_p1
            reason = f"Cobertura {cov_m:.1f}m (> {cov_t1:.0f}m)"
            if creata_cat == "EXMAE" and sug_disc > exmae_cov_cap:
                sug_disc = exmae_cov_cap
                exmae_capped = True
                reason += f" — tope EXMAE {int(exmae_cov_cap)}%"
        # Paso 14: No descontar / rotación sana
        else:
            rule_step = 14
            if s12 >= no_disc_min_sales and cov_m is not None and cov_m < no_disc_max_cov:
                rule_code = "no_discount_high_rotation"
                reason = f"No descontar: {int(round(s12))} pzas en 12m ({metrics['adjusted_monthly_sales_1d']}/mes) y cobertura {cov_m:.1f}m"
            else:
                rule_code = "healthy_rotation"
                reason = f"Rotación sana (cobertura {cov_m:.1f}m)" if cov_m is not None else "Sin sugerencia"

        # Regla mediana 90d: si el producto ya se vende con un descuento mayor y tiene sugerencia >0, conserva el mayor
        if sug_disc > 0 and curr_disc_5 > sug_disc:
            sug_disc = curr_disc_5
            reason += f"; conserva mediana 90d ({int(curr_disc_5)}%)"

        # Redondeo estricto a múltiplo de 5 y tope global 60% (SIN piso de margen)
        sug_disc = round_discount_to_multiple_of_5(min(sug_disc, global_cap), step=5, max_cap=global_cap)

        if price_review_flag:
            disc_price: Optional[float] = None
            margin_after: Optional[float] = None
            below_cost = False
        else:
            disc_price = round(list_price * (1.0 - sug_disc / 100.0), 2)
            margin_after = round(compute_margin_pct(list_price, sug_disc, unit_cost), 1)
            below_cost = bool(unit_cost > 0.0 and disc_price < unit_cost)

        rec = {
            "product_id": pid,
            "sku": p["sku"],
            "name": p["name"],
            "category": p["category"],
            "broad_category": broad_category_doc5(p.get("category")),
            "family": family,
            "creata_category": creata_cat,
            "status": p.get("status") or "",
            "supplier_id": p.get("supplier_id"),
            "supplier_name": sup_name,
            "pieces": int(round(total_stock)),
            "evaluatable_pieces": int(round(evaluatable_qty)),
            "protected_display_qty": int(round(prot_total)),
            "cost_value": round(total_stock * unit_cost, 2),
            "list_price": round(list_price, 2),
            "unit_cost": round(unit_cost, 2),
            "clean_units_12m": round(s12, 1),
            "months_available": metrics["months_available"],
            "adjusted_monthly_sales": metrics["adjusted_monthly_sales"],
            "adjusted_monthly_sales_1d": metrics["adjusted_monthly_sales_1d"],
            "days_available": metrics["days_available"],
            "days_no_sale_network": days_net,
            "max_days_no_sale_store": max_store_days,
            "coverage_months": cov_m,
            "is_new": metrics["is_new"],
            "current_discount_pct": curr_disc_5,
            "suggested_discount_pct": sug_disc,
            "discounted_price": disc_price,
            "margin_after_pct": margin_after,
            "below_cost": below_cost,
            "price_review_flag": price_review_flag,
            "exmae_capped": exmae_capped,
            "suggest_outlet": suggest_outlet,
            "top_excess_alert": top_excess_alert,
            "rule_step": rule_step,
            "rule_code": rule_code,
            "reason": reason,
            "metrics": metrics,
        }
        by_product[pid] = rec

        if rule_step == 3:
            new_in_evaluation.append(rec)
        elif rule_step == 4:
            no_discount.append(rec)
            if top_excess_alert:
                top_with_excess.append(rec)
        elif sug_disc > 0:
            discounts_by_product.append(rec)
        else:
            no_discount.append(rec)

    discounts_by_product.sort(key=lambda x: (-x["suggested_discount_pct"], -x["cost_value"], x["sku"]))
    new_in_evaluation.sort(key=lambda x: (x["days_available"], -x["cost_value"], x["sku"]))
    top_with_excess.sort(key=lambda x: (-(x["coverage_months"] or 0.0), -x["cost_value"], x["sku"]))
    no_discount.sort(key=lambda x: (-x["clean_units_12m"], x["sku"]))

    return {
        "by_product": by_product,
        "discounts_by_product": discounts_by_product,
        "new_in_evaluation": new_in_evaluation,
        "no_discount": no_discount,
        "top_with_excess": top_with_excess,
        "out_of_analysis": out_of_analysis,
        "summary": {
            "total_evaluated": len(by_product),
            "with_discount_count": len(discounts_by_product),
            "below_cost_count": sum(1 for r in discounts_by_product if r["below_cost"]),
            "suggest_outlet_count": sum(1 for r in discounts_by_product if r["suggest_outlet"]),
            "new_in_evaluation_count": len(new_in_evaluation),
            "no_discount_count": len(no_discount),
            "top_with_excess_count": len(top_with_excess),
            "out_of_analysis_count": len(out_of_analysis),
        },
    }


def _select_ideal_store_doc5(
    *,
    pid: int,
    model_upper: str,
    broad_cat: str,
    allowed_store_ids: List[int],
    ctx: Dict[str, Any],
    casa_ref_share: float,
    exiting_models_by_store: Dict[int, Set[str]],
    cooldown_same_store: Set[Tuple[int, int]],
) -> Tuple[Optional[int], str]:
    """Determina la tienda ideal por ventas 24m (SKU -> modelo -> categoría amplia; Casa Creata 70% PC)."""
    pc_sid = ctx["pc_store_id"]
    stores_by_id = ctx["stores_by_id"]
    store_age_days = ctx["store_age_days"]
    ref_days_limit = int(ctx["params"]("inv_analysis_new_store_ref_months", default=12) or 12) * 30

    def _effective_score(raw_map: Dict[int, float], sid: int) -> float:
        own = float(raw_map.get(sid, 0.0))
        st = stores_by_id[sid]
        is_young = store_age_days.get(sid, 9999) < ref_days_limit
        is_cc = str(st.get("code") or "").upper() == "CC"
        ref_sid = int(st["reference_store_id"]) if st.get("reference_store_id") else (pc_sid if is_cc else None)
        if (is_young or is_cc) and ref_sid is not None:
            ref_val = float(raw_map.get(ref_sid, 0.0)) * casa_ref_share
            return max(own, ref_val)
        return own

    eligible_sids = [
        sid
        for sid in allowed_store_ids
        if (pid, sid) not in cooldown_same_store
        and (not model_upper or model_upper not in exiting_models_by_store.get(sid, set()))
    ]
    if not eligible_sids:
        return None, "Sin tienda elegible"

    levels = [
        ("ventas 24m del SKU", ctx["sales_24m_by_store"].get(pid, {})),
        ("ventas 24m del modelo", ctx["model_sales_24m_by_store"].get(model_upper, {}) if model_upper else {}),
        ("ventas 24m de categoría", ctx["cat_sales_24m_by_store"].get(broad_cat, {})),
    ]
    for label, src_map in levels:
        scored = [(_effective_score(src_map, sid), sid) for sid in eligible_sids]
        best_val, best_sid = max(scored, key=lambda x: (x[0], -x[1]))
        if best_val > 0:
            return best_sid, f"Tienda ideal por {label}"

    return eligible_sids[0], "Tienda permitida disponible"


def compute_doc5_redistribution_plan(
    conn: sqlite3.Connection,
    params: Optional[ParamResolver] = None,
    as_of: Optional[date] = None,
    *,
    context: Optional[Dict[str, Any]] = None,
    protected_display: Optional[Dict[str, Any]] = None,
    discounts: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Genera el plan completo de redistribución DOC 5 Sec. 7.1, 7.2, 7.3 y 7.4.

    Incluye:
    - 7.1 Lentos en tienda (5 reglas: SALE rematar, SALE mover, REGRESA A CEDIS, REMATE EN PISO, VIGILAR).
    - 7.2 Almacén sin exhibir (5 grupos + tienda ideal 24m + Casa Creata 70% Puerto Cancún).
    - 7.3 Emparejamiento entra/sale (misma categoría amplia, recién llegados -> valor, nunca entrar modelo saliente).
    - 7.4 Órdenes sin coherencia (`years_covered = open_po_qty / (adjusted_monthly_sales * 12)`).
    - Interruptores apagados por defecto: `doc5_model_sample_enabled`, `doc5_min_exhibition_piece_enabled`.
    """
    ctx = context or load_doc5_context(conn, params=params, as_of=as_of)
    prot = protected_display or compute_protected_display_and_kit(conn, context=ctx)
    disc = discounts or compute_doc5_discount_suggestions(conn, context=ctx, protected_display=prot)
    params = ctx["params"]
    stores_by_id = ctx["stores_by_id"]
    store_ids_ordered = ctx["store_ids_ordered"]
    products_by_id = ctx["products_by_id"]
    disc_by_prod = disc["by_product"]
    prot_by_ps = prot["protected_qty_by_prod_store"]

    new_store_days = int(params("inv_analysis_new_store_days", default=100) or 100)
    move_min_12m = int(params("doc5_move_min_other_store_units_12m", default=3) or 3)
    return_cedis_min = int(params("doc5_return_cedis_min_annual_units", default=6) or 6)
    incoherent_po_months = float(params("doc5_incoherent_po_months", default=12.0) or 12.0)
    casa_ref_share = float(params("doc5_casa_creata_ref_share", default=0.70) or 0.70)
    rotates_no_disp_cov = float(params("inv_analysis_rotates_no_display_cov_months", default=4.0) or 4.0)
    model_sample_enabled = int(params("doc5_model_sample_enabled", default=0) or 0) == 1
    min_exh_piece_enabled = int(params("doc5_min_exhibition_piece_enabled", default=0) or 0) == 1

    # Conteo de piezas por (tienda, modelo) para el interruptor opcional `doc5_model_sample_enabled`
    model_pieces_in_store: Dict[Tuple[int, str], float] = defaultdict(float)
    for pid, drec in disc_by_prod.items():
        mu = str(products_by_id[pid].get("model_name") or "").strip().upper()
        if not mu:
            continue
        for sid, sq in ctx["store_qty"].get(pid, {}).items():
            if sq > 0:
                model_pieces_in_store[(sid, mu)] += sq

    # Pre-identificar tiendas donde cada producto ya es lento (para no mover de lento -> lento)
    slow_stores_by_prod: Dict[int, Set[int]] = defaultdict(set)
    for pid, drec in disc_by_prod.items():
        th = get_doc5_family_thresholds(drec["family"], params)
        for sid, dns in drec["metrics"]["days_no_sale_store"].items():
            if dns >= th["slow_days"]:
                slow_stores_by_prod[pid].add(sid)

    # 7.1 Lentos en tienda (5 reglas exactas)
    slow_by_store: Dict[int, List[Dict[str, Any]]] = {sid: [] for sid in store_ids_ordered}
    exiting_models_by_store: Dict[int, Set[str]] = defaultdict(set)
    freed_slots_by_store_cat: Dict[Tuple[int, str], List[Dict[str, Any]]] = defaultdict(list)

    for pid, drec in disc_by_prod.items():
        if drec["is_new"]:
            continue
        p = products_by_id[pid]
        family = drec["family"]
        th = get_doc5_family_thresholds(family, params)
        model_u = str(p.get("model_name") or "").strip().upper()
        is_descon = drec["creata_category"] == "DESCON" or (p.get("status") in ("Baja", "Rezagado", "Outlet", "Sustituto"))
        allowed_sids = ctx["allowed_stores_by_prod"].get(pid, [])

        for sid in store_ids_ordered:
            sq = float(ctx["store_qty"].get(pid, {}).get(sid, 0.0))
            if sq <= 0 or ctx["store_age_days"].get(sid, 0) < new_store_days:
                continue
            prot_q = float(prot_by_ps.get((pid, sid), 0.0))
            unprot_q = max(0.0, sq - prot_q)
            if unprot_q <= 0:
                continue

            dns = drec["metrics"]["days_no_sale_store"].get(sid, 0)
            if dns < th["slow_days"]:
                continue

            # Interruptores opcionales apagados por defecto (0)
            if min_exh_piece_enabled and unprot_q <= 1 and drec["clean_units_12m"] >= return_cedis_min:
                continue
            if model_sample_enabled and model_u and model_pieces_in_store.get((sid, model_u), 0.0) <= 1 and drec["clean_units_12m"] >= return_cedis_min:
                continue

            # Buscar mejor otra tienda permitida que vendió >= 3 pzas en 12m (y no tiene exhibición ni cooldown)
            best_other_sid: Optional[int] = None
            best_other_sales = 0.0
            for csid in allowed_sids:
                if csid == sid or csid in slow_stores_by_prod.get(pid, set()):
                    continue
                if (pid, csid) in ctx["cooldown_same_store"] or ctx["store_qty"].get(pid, {}).get(csid, 0.0) > 0:
                    continue
                cs12 = float(ctx["sales_12m_by_store"].get(pid, {}).get(csid, 0.0))
                if cs12 >= move_min_12m and (cs12 > best_other_sales or (cs12 == best_other_sales and best_other_sid is not None and csid < best_other_sid)):
                    best_other_sales = cs12
                    best_other_sid = csid

            cyc = compute_doc5_slow_cycle_discount(dns, family, params, current_discount_pct=drec["current_discount_pct"])
            target_sid: Optional[int] = None
            action_disc = max(drec["suggested_discount_pct"], cyc["discount_pct"])

            # 5 reglas exactas Sec. 7.1
            if is_descon or drec["suggested_discount_pct"] >= float(params("doc5_liquidation_pct", default=55.0) or 55.0):
                rule_id = 1
                action_code = "SALE_REMATAR"
                action_label = "SALE: rematar y enviar a outlet"
                explanation = f"{drec['creata_category']} con {dns}d sin venta en {stores_by_id[sid]['name']}. Rematar ({int(action_disc)}%) y enviar a outlet."
            elif best_other_sid is not None:
                rule_id = 2
                action_code = "SALE_MOVER"
                target_sid = best_other_sid
                t_name = stores_by_id[best_other_sid]["name"]
                action_label = f"SALE: mover a {t_name}"
                action_disc = drec["suggested_discount_pct"]
                explanation = f"Sin venta {dns}d en {stores_by_id[sid]['name']}; en {t_name} vendió {int(round(best_other_sales))} pzas en 12m."
            elif drec["metrics"]["is_cedis_only_category"] and drec["metrics"]["annualized_sales"] >= return_cedis_min:
                rule_id = 3
                action_code = "REGRESA_CEDIS"
                action_label = "REGRESA A CEDIS"
                action_disc = drec["suggested_discount_pct"]
                explanation = f"Categoría CEDIS con {drec['metrics']['annualized_sales']:.1f} pzas/año en red y {dns}d sin venta en {stores_by_id[sid]['name']}."
            elif family != "accessories" or dns >= th["step2_days"]:
                rule_id = 4
                action_code = "REMATE_EN_PISO"
                action_label = "REMATE EN PISO"
                outlet_note = " (superó 14d en 50%: sugerir envío a outlet)" if cyc["suggest_outlet"] else ""
                explanation = f"Lleva {dns}d sin venta en {stores_by_id[sid]['name']} sin otra tienda destino. Remate en piso al {int(action_disc)}%{outlet_note}."
            else:
                rule_id = 5
                action_code = "VIGILAR"
                action_label = "VIGILAR"
                explanation = f"Accesorio en primer tramo ({dns}d sin venta, {int(action_disc)}%). Vigilar hasta {th['step2_days']}d."

            frees_slot = action_code in ("SALE_REMATAR", "SALE_MOVER", "REGRESA_CEDIS")
            if frees_slot and model_u:
                exiting_models_by_store[sid].add(model_u)

            row_slow = {
                "product_id": pid,
                "sku": p["sku"],
                "name": p["name"],
                "model_name": (p.get("model_name") or "").strip(),
                "category": p["category"],
                "broad_category": drec["broad_category"],
                "family": family,
                "creata_category": drec["creata_category"],
                "supplier_name": drec["supplier_name"],
                "store_id": sid,
                "store_code": stores_by_id[sid]["code"],
                "store_name": stores_by_id[sid]["name"],
                "pieces": int(round(unprot_q)),
                "cost_value": round(unprot_q * drec["unit_cost"], 2),
                "days_no_sale": dns,
                "own_sales_12m": int(round(ctx["sales_12m_by_store"].get(pid, {}).get(sid, 0.0))),
                "network_sales_12m": int(round(drec["clean_units_12m"])),
                "adjusted_monthly_sales": drec["adjusted_monthly_sales"],
                "rule_id": rule_id,
                "action_code": action_code,
                "action_label": action_label,
                "target_store_id": target_sid,
                "target_store_name": stores_by_id[target_sid]["name"] if target_sid else None,
                "suggested_discount_pct": round_discount_to_multiple_of_5(action_disc, step=5, max_cap=float(params("doc5_global_cap_pct", default=60.0) or 60.0)),
                "frees_slot": frees_slot,
                "explanation": explanation,
            }
            slow_by_store[sid].append(row_slow)
            if frees_slot:
                freed_slots_by_store_cat[(sid, drec["broad_category"])].append(row_slow)

    for sid in store_ids_ordered:
        slow_by_store[sid].sort(key=lambda x: (x["rule_id"], -x["days_no_sale"], -x["cost_value"], x["sku"]))

    # 7.2 Almacén sin exhibir (5 grupos + tienda ideal 24m + Casa Creata 70% PC)
    unexhibited_warehouse: List[Dict[str, Any]] = []
    unexhibited_group_counts: Dict[str, int] = defaultdict(int)
    enter_candidates_by_store_cat: Dict[Tuple[int, str], List[Dict[str, Any]]] = defaultdict(list)

    for pid, drec in disc_by_prod.items():
        cedis_q = float(ctx["cedis_qty"].get(pid, 0.0))
        if cedis_q <= 0:
            continue
        total_st = sum(ctx["store_qty"].get(pid, {}).values())
        if total_st > 0 or pid in ctx["cooldown_almacen_60d"]:
            continue

        p = products_by_id[pid]
        model_u = str(p.get("model_name") or "").strip().upper()
        bc = drec["broad_category"]
        is_descon = drec["creata_category"] == "DESCON" or (p.get("status") in ("Baja", "Rezagado", "Outlet", "Sustituto"))
        cov_m = drec["coverage_months"]

        if is_descon:
            grp_id, grp_label = 5, "Descontinuado en almacén"
        elif drec["is_new"]:
            grp_id, grp_label = 1, "Recién llegado"
        elif drec["clean_units_12m"] > 0 and cov_m is not None and cov_m <= rotates_no_disp_cov:
            grp_id, grp_label = 2, "Rota sin exhibir"
        elif drec["clean_units_12m"] > 0:
            grp_id, grp_label = 3, "Con demanda sin exhibir"
        else:
            grp_id, grp_label = 4, "Sin venta reciente"

        ideal_sid, ideal_reason = _select_ideal_store_doc5(
            pid=pid,
            model_upper=model_u,
            broad_cat=bc,
            allowed_store_ids=ctx["allowed_stores_by_prod"].get(pid, []),
            ctx=ctx,
            casa_ref_share=casa_ref_share,
            exiting_models_by_store=exiting_models_by_store,
            cooldown_same_store=ctx["cooldown_same_store"],
        )
        cedis_val = round(float(ctx["cedis_cost"].get(pid, 0.0)), 2)

        u_row = {
            "product_id": pid,
            "sku": p["sku"],
            "name": p["name"],
            "model_name": (p.get("model_name") or "").strip(),
            "category": p["category"],
            "broad_category": bc,
            "creata_category": drec["creata_category"],
            "supplier_name": drec["supplier_name"],
            "cedis_qty": int(round(cedis_q)),
            "cedis_cost_value": cedis_val,
            "is_new": drec["is_new"],
            "days_available": drec["days_available"],
            "clean_units_12m": drec["clean_units_12m"],
            "adjusted_monthly_sales": drec["adjusted_monthly_sales"],
            "coverage_months": cov_m,
            "group_id": grp_id,
            "group_label": grp_label,
            "ideal_store_id": ideal_sid,
            "ideal_store_name": stores_by_id[ideal_sid]["name"] if ideal_sid else None,
            "ideal_store_reason": ideal_reason,
            "suggested_discount_pct": drec["suggested_discount_pct"],
        }
        unexhibited_warehouse.append(u_row)
        unexhibited_group_counts[grp_label] += 1

        if grp_id in (1, 3, 4) and ideal_sid is not None:
            enter_candidates_by_store_cat[(ideal_sid, bc)].append(u_row)

    unexhibited_warehouse.sort(key=lambda x: (x["group_id"], -x["cedis_cost_value"], x["sku"]))

    # 7.3 Emparejamiento ENTRA / SALE (misma categoría amplia, recién llegados primero -> mayor valor,
    # nunca entrar un modelo que está saliendo de esa tienda)
    enter_exit_pairs: List[Dict[str, Any]] = []
    used_enter_pids: Set[int] = set()

    for (sid, bc), exits in sorted(freed_slots_by_store_cat.items()):
        # Candidatos ideales para esta tienda y categoría amplia + respaldo de cualquier producto permitido en esa tienda/cat
        cands = list(enter_candidates_by_store_cat.get((sid, bc), []))
        existing_ids = {c["product_id"] for c in cands}
        for u_row in unexhibited_warehouse:
            upid = u_row["product_id"]
            if upid in existing_ids or u_row["group_id"] not in (1, 3, 4) or u_row["broad_category"] != bc:
                continue
            if sid in ctx["allowed_stores_by_prod"].get(upid, []) and (upid, sid) not in ctx["cooldown_same_store"]:
                cands.append(u_row)
                existing_ids.add(upid)

        # Prioridad: recién llegados primero -> tienda ideal coincide -> mayor valor en CEDIS -> mayor venta ajustada
        cands.sort(
            key=lambda c: (
                0 if c["is_new"] else 1,
                0 if c["ideal_store_id"] == sid else 1,
                -c["cedis_cost_value"],
                -c["adjusted_monthly_sales"],
                c["sku"],
            )
        )

        exiting_models = exiting_models_by_store.get(sid, set())
        for ex in exits:
            chosen = None
            for cand in cands:
                cpid = cand["product_id"]
                if cpid in used_enter_pids:
                    continue
                c_mod = cand["model_name"].upper()
                if c_mod and c_mod in exiting_models:
                    continue
                chosen = cand
                used_enter_pids.add(cpid)
                break
            if chosen is not None:
                enter_exit_pairs.append(
                    {
                        "store_id": sid,
                        "store_code": stores_by_id[sid]["code"],
                        "store_name": stores_by_id[sid]["name"],
                        "broad_category": bc,
                        "exit_product_id": ex["product_id"],
                        "exit_sku": ex["sku"],
                        "exit_name": ex["name"],
                        "exit_action": ex["action_label"],
                        "enter_product_id": chosen["product_id"],
                        "enter_sku": chosen["sku"],
                        "enter_name": chosen["name"],
                        "enter_is_new": chosen["is_new"],
                        "enter_cedis_cost_value": chosen["cedis_cost_value"],
                        "reason": f"Reemplazo misma categoría ({bc}): entra {'recién llegado ' if chosen['is_new'] else ''}{chosen['sku']} en lugar liberado por {ex['sku']}.",
                    }
                )

    # 7.4 Órdenes sin coherencia (`years_covered = open_po_qty / (adjusted_monthly_sales * 12)`)
    incoherent_orders: List[Dict[str, Any]] = []
    for pid, po_lines in ctx["open_po_lines_by_prod"].items():
        inc_q = float(ctx["incoming_qty"].get(pid, 0.0))
        if inc_q <= 0 or pid not in products_by_id:
            continue
        p = products_by_id[pid]
        creata_cat = resolve_product_category(p)
        drec = disc_by_prod.get(pid)
        if drec is not None:
            metrics = drec["metrics"]
            is_new = drec["is_new"]
            adj_m_raw = metrics["adjusted_monthly_sales_raw"]
            cov_m = drec["coverage_months"]
            s12 = drec["clean_units_12m"]
            sup_name = drec["supplier_name"]
        else:
            s12 = float(ctx["sales_12m_total"].get(pid, 0.0))
            metrics = compute_adjusted_sales_metrics(
                clean_units_12m=s12,
                first_receipt_date=ctx["first_receipt_any"].get(pid),
                first_sale_date=ctx["first_sale_any"].get(pid),
                as_of=ctx["as_of"],
                params=params,
                cedis_qty=float(ctx["cedis_qty"].get(pid, 0.0)),
                incoming_qty=inc_q,
                category=str(p.get("category") or ""),
            )
            is_new = metrics["is_new"]
            adj_m_raw = metrics["adjusted_monthly_sales_raw"]
            cov_m = metrics["coverage_months"]
            sup_name = (ctx["suppliers"].get(int(p["supplier_id"])) or {}).get("name", "") if p.get("supplier_id") else ""

        annual_rate = adj_m_raw * 12.0
        years_covered: Optional[float] = round(inc_q / annual_rate, 2) if annual_rate > 0 else None
        po_cov_months: Optional[float] = round(inc_q / adj_m_raw, 1) if adj_m_raw > 0 else None
        is_descon = creata_cat == "DESCON" or (p.get("status") in ("Baja", "Rezagado", "Outlet", "Sustituto"))

        incoherent_reason = ""
        if is_descon:
            incoherent_reason = f"Orden abierta en producto {creata_cat} ({int(round(inc_q))} pzas por llegar)"
        elif s12 <= 0 and not is_new:
            incoherent_reason = f"0 ventas en 12 meses con {int(round(inc_q))} pzas por llegar"
        elif (cov_m is not None and cov_m > incoherent_po_months) or (po_cov_months is not None and po_cov_months > incoherent_po_months):
            yc_txt = f"{years_covered:.1f} años" if years_covered is not None else "sin demanda"
            incoherent_reason = f"OC cubre {yc_txt} ({cov_m if cov_m is not None else po_cov_months:.1f}m > {incoherent_po_months:.0f}m)"

        if incoherent_reason:
            incoherent_orders.append(
                {
                    "product_id": pid,
                    "sku": p["sku"],
                    "name": p["name"],
                    "category": p["category"],
                    "creata_category": creata_cat,
                    "supplier_name": sup_name,
                    "open_po_qty": int(round(inc_q)),
                    "open_po_cost": round(float(ctx["incoming_cost"].get(pid, 0.0)), 2),
                    "clean_units_12m": round(s12, 1),
                    "adjusted_monthly_sales": round(adj_m_raw, 2),
                    "coverage_months": cov_m,
                    "years_covered": years_covered,
                    "po_numbers": sorted({ln["po_number"] for ln in po_lines if ln.get("po_number")}),
                    "lines": po_lines,
                    "reason": incoherent_reason,
                }
            )

    incoherent_orders.sort(key=lambda x: (-x["open_po_cost"], -(x["years_covered"] or 999.0), x["sku"]))

    return {
        "slow_by_store": slow_by_store,
        "unexhibited_warehouse": unexhibited_warehouse,
        "unexhibited_group_counts": dict(unexhibited_group_counts),
        "enter_exit_pairs": enter_exit_pairs,
        "incoherent_orders": incoherent_orders,
        "feature_flags": {
            "doc5_model_sample_enabled": model_sample_enabled,
            "doc5_min_exhibition_piece_enabled": min_exh_piece_enabled,
        },
        "summary": {
            "slow_total_rows": sum(len(v) for v in slow_by_store.values()),
            "unexhibited_count": len(unexhibited_warehouse),
            "enter_exit_pairs_count": len(enter_exit_pairs),
            "incoherent_orders_count": len(incoherent_orders),
            "incoherent_orders_cost": round(sum(o["open_po_cost"] for o in incoherent_orders), 2),
        },
    }


def compute_quarterly_threshold_validation(
    conn: sqlite3.Connection,
    params: Optional[ParamResolver] = None,
    as_of: Optional[date] = None,
    *,
    context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Validación trimestral de plazos lentos (DOC 5 Sec. 10 — 100% SOLO LECTURA, no modifica parámetros).

    Evalúa productos cuya primera entrada ocurrió hace más de 240 días:
    - Porcentaje con primera venta a 30, 60, 90, 120, 150, 180 y 240 días desde entrada.
    - De los que llegaron sin venta al plazo actual de su familia, % que vendió en los 90 días siguientes.
    """
    ctx = context or load_doc5_context(conn, params=params, as_of=as_of)
    params = ctx["params"]
    as_of = ctx["as_of"]
    milestones = (30, 60, 90, 120, 150, 180, 240)

    by_family: Dict[str, Dict[str, Any]] = {}
    for fam in ("accessories", "decor", "furniture"):
        th = get_doc5_family_thresholds(fam, params)
        by_family[fam] = {
            "family": fam,
            "current_slow_days": th["slow_days"],
            "cohort_size": 0,
            "first_sale_hits": {m: 0 for m in milestones},
            "reached_threshold_unsold": 0,
            "sold_in_next_90d": 0,
        }

    for p in ctx["products"]:
        pid = int(p["id"])
        creata_cat = resolve_product_category(p)
        out_flag, _ = _is_out_of_analysis_doc5(p, creata_cat)
        if out_flag:
            continue

        entry_dt = parse_date(ctx["first_receipt_any"].get(pid))
        if entry_dt is None:
            continue
        age_days = (as_of - entry_dt).days
        if age_days <= 240:
            continue

        fam = classify_doc5_product_family(p.get("category"), p.get("catalog_subcategory"))
        bucket = by_family[fam]
        bucket["cohort_size"] += 1

        fs_dt = parse_date(ctx["first_sale_any"].get(pid))
        days_to_first_sale: Optional[int] = (fs_dt - entry_dt).days if (fs_dt is not None and fs_dt >= entry_dt) else None

        for m in milestones:
            if days_to_first_sale is not None and days_to_first_sale <= m:
                bucket["first_sale_hits"][m] += 1

        slow_d = bucket["current_slow_days"]
        # Llegó sin venta al plazo lento de su familia (primera venta fue después del plazo o nunca vendió)
        if days_to_first_sale is None or days_to_first_sale > slow_d:
            bucket["reached_threshold_unsold"] += 1
            if days_to_first_sale is not None and days_to_first_sale <= (slow_d + 90):
                bucket["sold_in_next_90d"] += 1

    families_out: Dict[str, Dict[str, Any]] = {}
    total_cohort = 0
    total_hits = {m: 0 for m in milestones}
    total_unsold_at_th = 0
    total_sold_next_90 = 0

    for fam, b in by_family.items():
        n = b["cohort_size"]
        total_cohort += n
        total_unsold_at_th += b["reached_threshold_unsold"]
        total_sold_next_90 += b["sold_in_next_90d"]
        pct_by_day = {}
        for m in milestones:
            total_hits[m] += b["first_sale_hits"][m]
            pct_by_day[f"d{m}_pct"] = round((b["first_sale_hits"][m] / n) * 100.0, 1) if n > 0 else 0.0
        unsold_n = b["reached_threshold_unsold"]
        next90_pct = round((b["sold_in_next_90d"] / unsold_n) * 100.0, 1) if unsold_n > 0 else 0.0
        families_out[fam] = {
            "family": fam,
            "current_slow_days": b["current_slow_days"],
            "cohort_size": n,
            "first_sale_pct_by_day": pct_by_day,
            "reached_threshold_unsold_count": unsold_n,
            "sold_in_next_90d_count": b["sold_in_next_90d"],
            "sold_in_next_90d_pct": next90_pct,
        }

    return {
        "readonly": True,
        "as_of": as_of.isoformat(),
        "min_age_days": 240,
        "milestones_days": list(milestones),
        "total_cohort_size": total_cohort,
        "total_first_sale_pct_by_day": {
            f"d{m}_pct": round((total_hits[m] / total_cohort) * 100.0, 1) if total_cohort > 0 else 0.0
            for m in milestones
        },
        "total_reached_threshold_unsold": total_unsold_at_th,
        "total_sold_in_next_90d_pct": round((total_sold_next_90 / total_unsold_at_th) * 100.0, 1)
        if total_unsold_at_th > 0
        else 0.0,
        "by_family": families_out,
    }


def compute_doc5_full_bundle(
    conn: sqlite3.Connection,
    params: Optional[ParamResolver] = None,
    as_of: Optional[date] = None,
) -> Dict[str, Any]:
    """Ejecuta de extremo a extremo todo el motor DOC 5 compartiendo una sola lectura de BD (0 PII)."""
    ctx = load_doc5_context(conn, params=params, as_of=as_of)
    prot = compute_protected_display_and_kit(conn, context=ctx)
    disc = compute_doc5_discount_suggestions(conn, context=ctx, protected_display=prot)
    red = compute_doc5_redistribution_plan(conn, context=ctx, protected_display=prot, discounts=disc)
    qval = compute_quarterly_threshold_validation(conn, context=ctx)
    return {
        "as_of": ctx["as_of"].isoformat(),
        "protected_display": prot,
        "bed_kit_board": prot["bed_kit_board"],
        "kit_transfer_suggestions": prot["kit_transfer_suggestions"],
        "display_protected": prot["display_protected"],
        "doc5_discounts": disc,
        "doc5_redistribution": red,
        "quarterly_threshold_validation": qval,
    }
