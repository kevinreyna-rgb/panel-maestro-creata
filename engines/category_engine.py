"""Motor determinista de categorización única de productos (Complemento 22 dic 2026 — DOC 4).

Implementa:
- Fuente única de verdad `resolve_product_category(product)` sobre las 9 categorías + ARCHIVADO:
  TOP, EXMAE, LINE, NEW, DESCON, SPEC, PROJECT, SERV, TALLER, ARCHIVADO.
- Equivalencias bidireccionales con el estatus legado (`products.status` + `is_top_manual`).
- Cascada de evaluación inicial en 10 pasos y régimen estable en 6 pasos (Sec. 2 y 5.5),
  100% parametrizada desde `parameters` (cero constantes fijas de negocio, sin LLM).
- Reglas de frecuencia (día 26, salida de NEW a los 60 días, máx. 1 cambio/mes salvo NEW,
  rechazado no se repropone hasta el mes siguiente, fijación manual con fecha de revisión).
- Flujo de aprobación (Comercial confirma/rechaza; Dirección aprueba entradas/salidas de
  TOP y EXMAE) con registro en `product_category_history` (inalterable) + `audit_log`.
- Ciclo de descuento DESCON (Sec. 5.8): inicio 30%, +5 pp cada 14 días hasta 50% (8 semanas),
  conservando descuento mayor si ya existe, + sugerencia a outlet tras 14 días en 50%.
- Carga inicial de Excel (`Catalogo categorizado CREATA 22 dic 2026.xlsx`) siempre como
  `proposed_category` para revisión antes de aplicar (Sec. 5.10).
"""

from __future__ import annotations

import io
import re
import sqlite3
import unicodedata
from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Set, Tuple

from db import now_iso, rows_to_dicts
from engines import (
    CREATA_CATEGORIES,
    CREATA_CATEGORY_LABELS,
    DIRECCION_APPROVAL_CATEGORIES,
    MANUAL_FIXED_CATEGORIES,
    ONBOARDING_CATEGORIES,
    ParamResolver,
    get_as_of_date,
    load_param_resolver,
    parse_date,
    round_discount_to_multiple_of_5,
)
from security import (
    AuthenticationFailedError,
    PermissionDeniedError,
    ValidationSecurityError,
    can_manage_accounts,
    get_active_delegations,
    has_action_permission,
    is_system_owner,
    record_audit,
    validate_reason,
    verify_personal_password,
)

CREATA_CATEGORIES_SET = frozenset(CREATA_CATEGORIES)

# Almacenes internos que cuentan para existencia de categorización (Sec. 5.6: excluye tránsito, garantías, préstamos, mermas)
INTERNAL_STOCK_LOCATION_TYPES = frozenset(
    {
        "cedis",
        "cedis_revision",
        "store_floor",
        "store_warehouse",
        "rezagados",
        "reparaciones",
        "outlet",
        "incompletos",
    }
)

_CHAIR_KEYWORDS = ("silla", "banco", "taburete", "banqueta")

_SERV_CATEGORIES = frozenset({"servicios", "servicio", "fletes", "flete", "logistica"})
_SERV_KEYWORDS = (
    "flete",
    "coordinacion logistica",
    "servicio logistico",
    "servicios logisticos",
    "instalacion",
    "proteccion de tela",
    "repelente de tela",
    "interes financiero",
    "intereses financieros",
    "maniobra",
    "servicio de ",
    "servicios varios",
)

_TALLER_CATEGORIES = frozenset(
    {
        "telas",
        "tela",
        "insumos",
        "insumos taller",
        "materia prima",
        "materia prima de taller",
        "productos bodega",
    }
)
_TALLER_KEYWORDS = (
    "tela ",
    " telas",
    "telfor",
    "telart",
    "maqfor",
    "maq ",
    "insumo",
    "tapiceria",
    "materia prima",
    "patas de repuesto",
    "herraje",
    "hule espuma",
    "por metro",
    "metro lineal",
)
# Excepción explícita DOC 4 p. 5: rellenos de cojín se venden al cliente, NO son materia prima de taller.
_TALLER_EXCLUDE_KEYWORDS = ("relleno", "cojin")

_PROJECT_KEYWORDS = ("proyecto", "mueble especial proyecto")
_SPEC_KEYWORDS = ("producto especial", "mueble especial", "clave generica", "sobre diseno", "sobre medida")
_EXMAE_SIGLA_RE = re.compile(r"^(?:T1[\s\-_/]*)?(?:EMCL|EMC|EMA|CASA\s+CREATA)\b", re.IGNORECASE)
_DISCONTINUED_RE = re.compile(r"\b(?:DESCONTINUAD[OA]|ZZ\(DESCONTINUADO\)|DESC[\-\s])", re.IGNORECASE)
_EXCLUDED_PEAK_CLASSES = frozenset({"Proyecto", "Atípico", "Sin clasificar"})


def _norm(raw: Any) -> str:
    txt = " ".join(str(raw or "").strip().split())
    if not txt:
        return ""
    decomposed = unicodedata.normalize("NFD", txt)
    no_acc = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return no_acc.lower()


def _is_chair_or_stool(product: Dict[str, Any]) -> bool:
    hay = " ".join(
        _norm(product.get(k))
        for k in ("name", "catalog_subcategory", "category", "model_name")
    )
    return any(kw in hay for kw in _CHAIR_KEYWORDS)


def _model_group_key(product: Dict[str, Any]) -> str:
    raw = " ".join(str(product.get("model_name") or "").strip().split())
    if not raw:
        return f"__sku__:{product.get('sku') or product.get('id')}"
    return raw.upper()


def normalize_creata_category(raw: Any) -> Optional[str]:
    """Normaliza un código de categoría CREATA al valor canónico o devuelve None si no es válido."""
    txt = " ".join(str(raw or "").strip().split())
    if not txt:
        return None
    up = unicodedata.normalize("NFD", txt)
    up = "".join(ch for ch in up if unicodedata.category(ch) != "Mn").upper()
    if up in CREATA_CATEGORIES_SET:
        return up
    aliases = {
        "GANADOR": "TOP",
        "GANADORES": "TOP",
        "EXHIBICION MAESTRA": "EXMAE",
        "MAESTRA": "EXMAE",
        "DE LINEA": "LINE",
        "LINEA": "LINE",
        "NUEVO": "NEW",
        "NUEVO EN EVALUACION": "NEW",
        "DESCONTINUADO": "DESCON",
        "ESPECIAL": "SPEC",
        "PROYECTO": "PROJECT",
        "SERVICIO": "SERV",
        "SERVICIOS": "SERV",
        "MATERIA PRIMA": "TALLER",
        "MATERIA PRIMA DE TALLER": "TALLER",
    }
    return aliases.get(up)


def map_legacy_status_to_category(
    status: Optional[str],
    *,
    is_top_manual: Any = None,
    base_product_id: Any = None,
    category: str = "",
    name: str = "",
    supplier_type: str = "",
) -> str:
    """Convierte el estatus legado (`products.status`) a la categoría única de DOC 4 (Sec. 4)."""
    direct = normalize_creata_category(status)
    if direct in CREATA_CATEGORIES_SET:
        return direct

    st = (status or "").strip()
    if st == "Baja":
        return "ARCHIVADO"
    if st in ("Rezagado", "Outlet", "Sustituto"):
        return "DESCON"
    if is_top_manual is not None and str(is_top_manual).strip() not in ("", "0", "false", "False"):
        try:
            if int(is_top_manual) == 1:
                return "TOP"
        except (TypeError, ValueError):
            pass
    if st == "Maestra":
        return "EXMAE"
    if st == "Complemento":
        return "LINE"
    if st in ("Candidato", "Prueba"):
        return "NEW"
    if st == "Bajo pedido":
        if base_product_id not in (None, ""):
            return "SPEC"
        n_cat = _norm(category)
        n_name = _norm(name)
        if _norm(supplier_type) == "servicio" or n_cat in _SERV_CATEGORIES:
            return "SERV"
        if n_cat in _TALLER_CATEGORIES and not any(k in n_name for k in _TALLER_EXCLUDE_KEYWORDS):
            return "TALLER"
        if any(k in n_cat or k in n_name for k in _PROJECT_KEYWORDS):
            return "PROJECT"
        if any(k in n_name for k in _SPEC_KEYWORDS) or "variante" in n_name:
            return "SPEC"
        return "LINE"
    # Sin definir u otro valor inicial -> NEW (Sec. 5.10: entran como NEW y se calculan en primera corrida)
    return "NEW"


def map_category_to_legacy_status(
    creata_category: str,
    *,
    current_status: str = "",
) -> Tuple[str, Optional[int]]:
    """Traduce una categoría CREATA a `(legacy_status, is_top_manual)` para mantener espejo compatible."""
    cat = normalize_creata_category(creata_category) or "NEW"
    if cat == "TOP":
        return "Maestra", 1
    if cat == "EXMAE":
        return "Maestra", None
    if cat == "LINE":
        return "Complemento", None
    if cat == "NEW":
        return ("Prueba" if current_status == "Prueba" else "Candidato"), None
    if cat == "DESCON":
        return (current_status if current_status in ("Rezagado", "Outlet") else "Rezagado"), None
    if cat in ("SPEC", "PROJECT", "SERV", "TALLER"):
        return "Bajo pedido", None
    if cat == "ARCHIVADO":
        return "Baja", None
    return "Candidato", None


def resolve_product_category(product: Dict[str, Any]) -> str:
    """Fuente única de verdad de categoría vigente para cualquier motor o ruta."""
    direct = normalize_creata_category(product.get("creata_category"))
    if direct:
        return direct
    return map_legacy_status_to_category(
        product.get("status"),
        is_top_manual=product.get("is_top_manual"),
        base_product_id=product.get("base_product_id"),
        category=str(product.get("category") or ""),
        name=str(product.get("name") or ""),
        supplier_type=str(product.get("supplier_kind") or product.get("supplier_type") or ""),
    )


def should_run_monthly_recalc(as_of: date, params: ParamResolver) -> bool:
    """True si `as_of` coincide con el día del mes configurado para recálculo mensual (día 26)."""
    recalc_day = int(params("cat_recalc_day_of_month", default=26) or 26)
    return as_of.day == recalc_day


def compute_descon_cycle_step(
    days_in_descon: int,
    current_discount_pct: float,
    params: ParamResolver,
    *,
    category: Optional[str] = None,
    paused: bool = False,
) -> Dict[str, Any]:
    """Calcula el escalón vigente del ciclo de descuento DESCON (Complemento 22 dic Sec. 5.8).

    Regla parametrizada:
    - Inicia en 30% (reemplaza el inicio anterior en 40%), múltiplos de 5.
    - Sube +5 pp cada 14 días (2 semanas) hasta tope 50% (30, 35, 40, 45, 50% en 8 semanas).
    - Si el producto ya tiene un descuento mayor al inicial, conserva el mayor y continúa el ciclo desde ahí.
    - Tras 14 días (2 semanas) en 50% sin agotarse, sugiere envío a outlet.
    """
    start_pct = float(params("descon_step_start_pct", category=category, default=30.0) or 30.0)
    step_pp = max(1.0, float(params("descon_step_increment_pp", category=category, default=5.0) or 5.0))
    interval_days = max(1, int(params("descon_step_interval_days", category=category, default=14) or 14))
    max_pct = float(params("descon_max_discount_pct", category=category, default=50.0) or 50.0)
    outlet_wait = max(1, int(params("descon_outlet_wait_days_at_max", category=category, default=14) or 14))
    disc_mult = max(1, int(params("inv_analysis_discount_multiple", category=category, default=5) or 5))
    max_cap = float(params("inv_analysis_max_discount_pct", category=category, default=60.0) or 60.0)

    curr_snapped = round_discount_to_multiple_of_5(
        max(0.0, float(current_discount_pct or 0.0)),
        step=disc_mult,
        max_cap=max_cap,
    )
    start_snapped = round_discount_to_multiple_of_5(start_pct, step=disc_mult, max_cap=max_cap)
    max_snapped = round_discount_to_multiple_of_5(max_pct, step=disc_mult, max_cap=max_cap)

    base_start = max(start_snapped, curr_snapped)
    days = max(0, int(days_in_descon or 0))

    if paused:
        return {
            "discount_pct": base_start,
            "base_start_pct": base_start,
            "max_discount_pct": max_snapped,
            "days_in_descon": days,
            "paused": True,
            "suggest_outlet": False,
            "next_step_pct": None,
            "next_step_in_days": None,
        }

    if base_start >= max_snapped:
        suggest_outlet = days >= outlet_wait
        return {
            "discount_pct": base_start,
            "base_start_pct": base_start,
            "max_discount_pct": max_snapped,
            "days_in_descon": days,
            "paused": False,
            "suggest_outlet": suggest_outlet,
            "next_step_pct": None,
            "next_step_in_days": 0 if suggest_outlet else max(0, outlet_wait - days),
        }

    steps_to_max = max(0, int(round((max_snapped - base_start) / step_pp)))
    days_to_reach_max = steps_to_max * interval_days
    steps_elapsed = days // interval_days
    target_pct = min(
        max_snapped,
        round_discount_to_multiple_of_5(base_start + steps_elapsed * step_pp, step=disc_mult, max_cap=max_cap),
    )
    suggest_outlet = days >= (days_to_reach_max + outlet_wait)
    if target_pct < max_snapped:
        next_step_pct: Optional[float] = min(max_snapped, round_discount_to_multiple_of_5(target_pct + step_pp, step=disc_mult, max_cap=max_cap))
        next_step_in_days: Optional[int] = interval_days - (days % interval_days)
    else:
        next_step_pct = None
        next_step_in_days = 0 if suggest_outlet else max(0, (days_to_reach_max + outlet_wait) - days)

    return {
        "discount_pct": target_pct,
        "base_start_pct": base_start,
        "max_discount_pct": max_snapped,
        "days_in_descon": days,
        "paused": False,
        "suggest_outlet": suggest_outlet,
        "next_step_pct": next_step_pct,
        "next_step_in_days": next_step_in_days,
    }


def _is_service_product(product: Dict[str, Any], supplier: Dict[str, Any]) -> bool:
    if _norm(supplier.get("supplier_type")) == "servicio":
        return True
    cat_n = _norm(product.get("category"))
    sub_n = _norm(product.get("catalog_subcategory"))
    name_n = _norm(product.get("name"))
    if cat_n in _SERV_CATEGORIES or sub_n in _SERV_CATEGORIES:
        return True
    hay = f"{cat_n} {sub_n} {name_n}"
    return any(kw in hay for kw in _SERV_KEYWORDS)


def _is_taller_product(product: Dict[str, Any]) -> bool:
    cat_n = _norm(product.get("category"))
    sub_n = _norm(product.get("catalog_subcategory"))
    name_n = _norm(product.get("name"))
    hay = f" {cat_n} {sub_n} {name_n} "
    # Excepción DOC 4 p. 5: rellenos de cojín son producto de venta, nunca TALLER
    if any(ex in hay for ex in _TALLER_EXCLUDE_KEYWORDS):
        return False
    if cat_n in _TALLER_CATEGORIES or sub_n in _TALLER_CATEGORIES:
        return True
    return any(kw in hay for kw in _TALLER_KEYWORDS)


def _is_project_named(product: Dict[str, Any]) -> bool:
    cat_n = _norm(product.get("category"))
    sub_n = _norm(product.get("catalog_subcategory"))
    name_n = _norm(product.get("name"))
    hay = f"{cat_n} {sub_n} {name_n}"
    return any(kw in hay for kw in _PROJECT_KEYWORDS)


def _is_spec_named(product: Dict[str, Any]) -> bool:
    if product.get("base_product_id") is not None:
        return True
    name_n = _norm(product.get("name"))
    sku_n = _norm(product.get("sku"))
    if any(kw in name_n for kw in _SPEC_KEYWORDS):
        return True
    return sku_n.startswith(("spec-", "esp-"))


def _has_exmae_sigla(product: Dict[str, Any], current_cat: str) -> bool:
    if product.get("status") == "Maestra" or current_cat in ("EXMAE", "TOP"):
        return True
    return bool(_EXMAE_SIGLA_RE.search(str(product.get("model_name") or "")))


def _is_marked_discontinued(product: Dict[str, Any], supplier: Dict[str, Any]) -> bool:
    if int(product.get("supplier_discontinued") or 0) == 1:
        return True
    if product.get("status") in ("Rezagado", "Outlet", "Sustituto"):
        return True
    sup_name = str(supplier.get("name") or "")
    if _DISCONTINUED_RE.search(sup_name):
        return True
    mod_name = str(product.get("model_name") or "")
    if _DISCONTINUED_RE.search(mod_name):
        return True
    return False


def _collect_category_signals(
    conn: sqlite3.Connection,
    params: ParamResolver,
    as_of: date,
    shared_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Recolecta todas las señales de BD necesarias para evaluar la cascada de DOC 4 en O(N)."""
    sd = shared_data or {}

    products = (
        sd["products"]
        if "products" in sd
        else rows_to_dicts(conn.execute("SELECT * FROM products WHERE archived = 0 ORDER BY id").fetchall())
    )
    products_by_id = {p["id"]: p for p in products}
    suppliers = (
        sd["suppliers"]
        if "suppliers" in sd
        else {s["id"]: s for s in rows_to_dicts(conn.execute("SELECT * FROM suppliers").fetchall())}
    )
    locations = (
        sd["locations"]
        if "locations" in sd
        else rows_to_dicts(conn.execute("SELECT * FROM locations WHERE active = 1").fetchall())
    )
    internal_loc_ids = {l["id"] for l in locations if l["location_type"] in INTERNAL_STOCK_LOCATION_TYPES}
    floor_loc_ids = {l["id"] for l in locations if l["location_type"] == "store_floor"}
    stores_ids = {
        s["id"]
        for s in (
            sd["stores"]
            if "stores" in sd
            else rows_to_dicts(conn.execute("SELECT id FROM stores WHERE active = 1").fetchall())
        )
    }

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
    peaks = (
        sd["peaks"]
        if "peaks" in sd
        else rows_to_dicts(conn.execute("SELECT * FROM sales_peaks").fetchall())
    )
    peaks_by_id = {pk["id"]: pk for pk in peaks}

    open_po_lines = (
        sd["open_po_lines"]
        if "open_po_lines" in sd
        else rows_to_dicts(
            conn.execute(
                """
                SELECT pol.*, po.current_promised_date, po.status AS po_status,
                       po.is_for_customer_order AS po_cust
                FROM purchase_order_lines pol
                JOIN purchase_orders po ON po.id = pol.po_id
                WHERE po.status IN ('draft', 'open', 'partial')
                  AND pol.line_status IN ('open', 'partial')
                """
            ).fetchall()
        )
    )
    received_po_lines = rows_to_dicts(
        conn.execute(
            """
            SELECT pol.product_id, pol.po_id, pol.qty_received, po.received_date, po.order_date
            FROM purchase_order_lines pol
            JOIN purchase_orders po ON po.id = pol.po_id
            WHERE (po.received_date IS NOT NULL OR po.status = 'received')
              AND COALESCE(pol.qty_received, 0) > 0
            """
        ).fetchall()
    )
    snap_rows = (
        sd["snap_rows"]
        if "snap_rows" in sd
        else rows_to_dicts(
            conn.execute(
                """
                SELECT ds.product_id, ds.location_id, ds.qty_physical
                FROM daily_snapshots ds
                JOIN products p ON p.id = ds.product_id
                WHERE p.archived = 0 AND ds.qty_physical > 0
                """
            ).fetchall()
        )
    )
    if "floor_display_events" in sd:
        floor_events = sd["floor_display_events"]
    else:
        try:
            floor_events = rows_to_dicts(
                conn.execute(
                    "SELECT product_id, store_id, event_type, event_date, qty_after FROM floor_display_events"
                ).fetchall()
            )
        except sqlite3.OperationalError:
            floor_events = []

    # 1. Existencias internas y piso actual
    stock_by_prod: Dict[int, float] = defaultdict(float)
    floor_qty_by_prod: Dict[int, float] = defaultdict(float)
    ever_on_floor: Set[int] = set()
    for inv in inv_rows:
        pid = int(inv["product_id"])
        lid = int(inv["location_id"])
        qty = max(0.0, float(inv["qty_physical"] or 0.0))
        if lid in internal_loc_ids:
            stock_by_prod[pid] += qty
        if lid in floor_loc_ids and qty > 0:
            floor_qty_by_prod[pid] += qty
            ever_on_floor.add(pid)

    for sr in snap_rows:
        if int(sr["location_id"]) in floor_loc_ids and float(sr["qty_physical"] or 0.0) > 0:
            ever_on_floor.add(int(sr["product_id"]))

    # 2. Eventos de piso / recepciones iniciales
    earliest_entry_by_prod: Dict[int, str] = {}
    receipt_events_by_prod: Dict[int, Set[str]] = defaultdict(set)
    for ev in floor_events:
        pid = int(ev["product_id"])
        etype = ev.get("event_type")
        edate = str(ev.get("event_date") or "")[:10]
        if etype == "entrada_piso":
            ever_on_floor.add(pid)
        if etype == "recepcion_inicial" and edate:
            receipt_events_by_prod[pid].add(edate)
            if pid not in earliest_entry_by_prod or edate < earliest_entry_by_prod[pid]:
                earliest_entry_by_prod[pid] = edate

    # 3. En tránsito (OC abiertas para inventario) + recepciones históricas (resurtidos 24m)
    ex90_enabled = bool(params("exclude_po_overdue_enabled", default=True))
    ex90_days = int(params("exclude_po_overdue_days", default=90) or 90)
    incoming_by_prod: Dict[int, float] = defaultdict(float)
    for pol in open_po_lines:
        pid = int(pol["product_id"])
        if pid not in products_by_id:
            continue
        is_cust = bool(pol.get("po_cust") or pol.get("po_for_customer") or pol.get("is_for_customer_order"))
        if is_cust:
            continue
        rem = max(0.0, float(pol["qty_ordered"] or 0.0) - float(pol["qty_received"] or 0.0))
        if rem <= 0:
            continue
        prom = parse_date(pol.get("current_promised_date"))
        if ex90_enabled and prom and (as_of - prom).days > ex90_days:
            continue
        incoming_by_prod[pid] += rem

    cutoff_24m = (as_of - timedelta(days=730)).isoformat()
    receipt_po_ids_by_prod: Dict[int, Set[int]] = defaultdict(set)
    replenish_months_24m_by_prod: Dict[int, Set[str]] = defaultdict(set)
    for rl in received_po_lines:
        pid = int(rl["product_id"])
        if pid not in products_by_id:
            continue
        rdate = str(rl.get("received_date") or rl.get("order_date") or "")[:10]
        receipt_po_ids_by_prod[pid].add(int(rl["po_id"]))
        if rdate:
            if pid not in earliest_entry_by_prod or rdate < earliest_entry_by_prod[pid]:
                earliest_entry_by_prod[pid] = rdate
            if rdate >= cutoff_24m:
                replenish_months_24m_by_prod[pid].add(rdate[:7])

    for pid, rdates in receipt_events_by_prod.items():
        for rdate in rdates:
            if rdate >= cutoff_24m:
                replenish_months_24m_by_prod[pid].add(rdate[:7])

    # 4. Ventas: detectar picos de proyecto por folio/monto/piezas + métricas 12m y totales
    iva_rate = float(params("iva_rate", default=0.16) or 0.16)
    folio_amount_limit = float(params("peak_folio_amount_mxn", default=1000000.0) or 1000000.0)
    units_general_limit = int(params("peak_folio_units_general", default=10) or 10)
    units_chairs_limit = int(params("peak_folio_units_chairs", default=20) or 20)
    archive_months = max(1, int(params("cat_archive_no_sale_months", default=12) or 12))
    descon_months = max(1, int(params("cat_descon_no_sale_months", default=12) or 12))

    cutoff_12m = (as_of - timedelta(days=365)).isoformat()
    cutoff_archive = (as_of - timedelta(days=int(round(archive_months * 30.4375)))).isoformat()
    cutoff_descon = (as_of - timedelta(days=int(round(descon_months * 30.4375)))).isoformat()

    folio_totals: Dict[str, float] = defaultdict(float)
    folio_model_units: Dict[Tuple[str, str], float] = defaultdict(float)
    folio_model_chair: Dict[Tuple[str, str], bool] = {}

    for r in sales_rows:
        if r.get("is_return"):
            continue
        if (r.get("order_status") or "").strip().lower() == "informativo":
            continue
        pid = int(r["product_id"])
        if pid not in products_by_id:
            continue
        u = float(r["units"] or 0.0)
        if u <= 0:
            continue
        folio = str(r.get("folio") or "")
        prod = products_by_id[pid]
        mkey = _model_group_key(prod)
        price_mult = 1.0 if r.get("price_includes_iva") else (1.0 + iva_rate)
        folio_totals[folio] += u * float(r["net_price_unit"] or 0.0) * price_mult
        folio_model_units[(folio, mkey)] += u
        folio_model_chair[(folio, mkey)] = _is_chair_or_stool(prod)

    clean_units_12m: Dict[int, float] = defaultdict(float)
    clean_units_archive: Dict[int, float] = defaultdict(float)
    clean_units_descon: Dict[int, float] = defaultdict(float)
    clean_units_all: Dict[int, float] = defaultdict(float)
    sale_months_12m: Dict[int, Set[str]] = defaultdict(set)
    project_units_all: Dict[int, float] = defaultdict(float)
    store_units_all: Dict[int, float] = defaultdict(float)
    distinct_folios_all: Dict[int, Set[str]] = defaultdict(set)

    for r in sales_rows:
        if (r.get("order_status") or "").strip().lower() == "informativo":
            continue
        pid = int(r["product_id"])
        if pid not in products_by_id:
            continue
        prod = products_by_id[pid]
        raw_u = float(r["units"] or 0.0)
        u = -abs(raw_u) if (r.get("is_return") and raw_u > 0) else raw_u
        sdate = str(r.get("sale_date") or "")[:10]
        ym = sdate[:7]
        folio = str(r.get("folio") or "")
        sid = r.get("store_id")
        branch_n = _norm(r.get("branch_name"))
        peak_id = r.get("peak_id")
        peak_cls = peaks_by_id[peak_id]["classification"] if (peak_id and peak_id in peaks_by_id) else None

        if u > 0 and folio:
            distinct_folios_all[pid].add(folio)

        mkey = _model_group_key(prod)
        lim = units_chairs_limit if folio_model_chair.get((folio, mkey)) else units_general_limit
        auto_project_folio = (
            folio_totals.get(folio, 0.0) >= folio_amount_limit
            or folio_model_units.get((folio, mkey), 0.0) >= lim
        )
        is_project_sale = (
            r.get("channel") == "Proyecto"
            or "proyecto" in branch_n
            or peak_cls == "Proyecto"
            or (peak_cls is None and auto_project_folio)
        )

        if is_project_sale:
            if u > 0:
                project_units_all[pid] += u
            continue

        # Venta de tienda física (excluyendo picos Atípico/Sin clasificar para estadística limpia)
        is_physical_store = (
            r.get("channel") == "Tienda"
            and (sid is None or sid in stores_ids)
            and not (r.get("source") == "paso2_ventas" and (sid is None or sid not in stores_ids))
        )
        if is_physical_store and u > 0:
            store_units_all[pid] += u

        if peak_cls in _EXCLUDED_PEAK_CLASSES:
            continue

        clean_units_all[pid] += u
        if sdate >= cutoff_12m:
            clean_units_12m[pid] += u
            if u > 0:
                sale_months_12m[pid].add(ym)
        if sdate >= cutoff_archive:
            clean_units_archive[pid] += u
        if sdate >= cutoff_descon:
            clean_units_descon[pid] += u

    # 5. Consolidar diccionario por producto
    signals: Dict[int, Dict[str, Any]] = {}
    for p in products:
        pid = int(p["id"])
        sup = suppliers.get(p["supplier_id"], {})
        if p.get("first_exhibition_date"):
            ever_on_floor.add(pid)

        entry_candidates = [
            p.get("first_received_date"),
            earliest_entry_by_prod.get(pid),
            p.get("first_exhibition_date"),
            p.get("trial_start_date"),
            str(p.get("created_at") or "")[:10] or None,
        ]
        valid_entry_dates = [d for d in entry_candidates if d and parse_date(str(d)[:10])]
        # Priorizar fecha real de recepción si existe; si no, primera exhibición / creación
        first_entry_str = valid_entry_dates[0][:10] if valid_entry_dates else None
        first_entry_dt = parse_date(first_entry_str) if first_entry_str else None
        days_since_entry = max(0, (as_of - first_entry_dt).days) if first_entry_dt else None

        receipts_cnt = max(len(receipt_po_ids_by_prod.get(pid, set())), len(receipt_events_by_prod.get(pid, set())))
        tot_proj = max(0.0, project_units_all.get(pid, 0.0))
        tot_store = max(0.0, store_units_all.get(pid, 0.0))
        tot_all_channels = tot_proj + tot_store
        project_share_pct = round((tot_proj / tot_all_channels) * 100.0, 1) if tot_all_channels > 0 else 0.0

        signals[pid] = {
            "product": p,
            "supplier": sup,
            "current_category": resolve_product_category(p),
            "stock_qty": round(max(0.0, stock_by_prod.get(pid, 0.0)), 2),
            "floor_qty": round(max(0.0, floor_qty_by_prod.get(pid, 0.0)), 2),
            "incoming_inv": round(max(0.0, incoming_by_prod.get(pid, 0.0)), 2),
            "clean_units_12m": round(max(0.0, clean_units_12m.get(pid, 0.0)), 2),
            "clean_units_archive": round(max(0.0, clean_units_archive.get(pid, 0.0)), 2),
            "clean_units_descon": round(max(0.0, clean_units_descon.get(pid, 0.0)), 2),
            "clean_units_all": round(max(0.0, clean_units_all.get(pid, 0.0)), 2),
            "distinct_sale_months_12m": len(sale_months_12m.get(pid, set())),
            "distinct_folios_all": len(distinct_folios_all.get(pid, set())),
            "project_units_all": round(tot_proj, 2),
            "store_units_all": round(tot_store, 2),
            "project_share_pct": project_share_pct,
            "never_in_store": (pid not in ever_on_floor) and tot_store <= 0.0,
            "never_exhibited": pid not in ever_on_floor,
            "receipts_count": receipts_cnt,
            "replenish_months_24m": len(replenish_months_24m_by_prod.get(pid, set())),
            "first_entry_date": first_entry_str,
            "days_since_first_entry": days_since_entry,
            "model_key": _model_group_key(p),
            "is_service": _is_service_product(p, sup),
            "is_taller": _is_taller_product(p),
            "is_project_named": _is_project_named(p),
            "is_spec_named": _is_spec_named(p),
            "has_exmae_sigla": _has_exmae_sigla(p, resolve_product_category(p)),
            "is_marked_discontinued": _is_marked_discontinued(p, sup),
        }

    return {
        "products": products,
        "products_by_id": products_by_id,
        "signals": signals,
    }


def compute_category_proposals(
    conn: sqlite3.Connection,
    params: Optional[ParamResolver] = None,
    as_of: Optional[date] = None,
    *,
    mode: str = "stable",
    write_proposals: bool = False,
    force_repropose: bool = False,
    only_new_60d: bool = False,
    shared_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Evalúa las reglas de categorización DOC 4 y genera propuestas (NUNCA modifica la vigente).

    - `mode="initial_10step"`: cascada completa en 10 pasos (Sec. 2).
    - `mode="stable"`: régimen estable en 6 pasos (`ARCHIVADO -> DESCON -> NEW -> TOP -> EXMAE -> LINE`),
      saltando `SPEC`, `PROJECT`, `SERV`, `TALLER` y fijados a mano (salvo vencimiento de `category_review_date`).
    - `only_new_60d=True`: evalúa únicamente productos en `NEW` que ya cumplieron `cat_new_max_age_days` (60d).
    """
    if mode not in ("stable", "initial_10step"):
        raise ValueError(f"Modo de categorización no válido: {mode}")

    as_of = as_of or get_as_of_date(conn)
    as_of_iso = as_of.isoformat()
    as_of_ym = as_of_iso[:7]
    params = params or load_param_resolver(conn)

    data = _collect_category_signals(conn, params, as_of, shared_data=shared_data)
    products = data["products"]
    signals = data["signals"]

    # Parámetros editables (cero constantes fijas)
    proj_min_share = float(params("cat_project_min_share_pct", default=80.0) or 80.0)
    proj_max_rec = int(params("cat_project_max_receipts", default=1) or 1)
    descon_min_age = int(params("cat_descon_min_age_days", default=150) or 150)
    spec_max_folios = int(params("cat_spec_max_folios", default=2) or 2)
    spec_max_rec = int(params("cat_spec_max_receipts", default=1) or 1)
    new_max_age = int(params("cat_new_max_age_days", default=60) or 60)
    new_max_units = int(params("cat_new_max_units_sold", default=3) or 3)
    top_cum_pct = float(params("cat_top_cum_units_pct", default=60.0) or 60.0)
    top_min_model_u = float(params("cat_top_min_model_units_12m", default=12) or 12)
    top_min_models = int(params("cat_top_min_models_per_cat", default=2) or 2)
    top_max_models = int(params("cat_top_max_models_per_cat", default=8) or 8)
    top_min_sku_u = float(params("cat_top_min_sku_units_12m", default=6) or 6)
    exmae_min_months = int(params("cat_exmae_min_sale_months_12m", default=4) or 4)
    exmae_min_units = float(params("cat_exmae_min_units_12m", default=6) or 6)
    exmae_min_repl = int(params("cat_exmae_min_replenish_months_24m", default=2) or 2)

    # Paso preliminar: evaluar pasos 1..7 (en initial_10step) o 1..3 (en stable) para identificar
    # qué productos compiten realmente en TOP / EXMAE / LINE (Sec. 2 y 5.5).
    pre_assigned: Dict[int, Tuple[str, str]] = {}
    review_due_ids: Set[int] = set()
    skipped_ids: Set[int] = set()

    for p in products:
        pid = int(p["id"])
        sig = signals[pid]
        cur_cat = sig["current_category"]
        pinned = int(p.get("category_pinned") or 0) == 1
        rev_date = (p.get("category_review_date") or "").strip()[:10]
        review_due = bool(pinned and rev_date and rev_date <= as_of_iso)
        if review_due:
            review_due_ids.add(pid)

        if only_new_60d:
            days_in = sig["days_since_first_entry"]
            if cur_cat != "NEW" or days_in is None or days_in < new_max_age:
                skipped_ids.add(pid)
                continue

        if mode == "stable":
            if cur_cat in MANUAL_FIXED_CATEGORIES:
                skipped_ids.add(pid)
                continue
            if pinned and not review_due:
                skipped_ids.add(pid)
                continue
        else:
            if pinned and not review_due:
                skipped_ids.add(pid)
                continue

        # Evaluar pasos previos a TOP según modo
        if mode == "initial_10step":
            # 1. SERV
            if sig["is_service"]:
                pre_assigned[pid] = ("SERV", "Servicio / flete / maniobra sin inventario de producto.")
                continue
            # 2. TALLER
            if sig["is_taller"]:
                pre_assigned[pid] = ("TALLER", "Tela o materia prima de taller (no producto terminado de tienda).")
                continue
            # 3. PROJECT
            if sig["is_project_named"] or (
                sig["project_share_pct"] >= proj_min_share
                and sig["project_units_all"] > 0
                and sig["never_in_store"]
                and sig["receipts_count"] <= proj_max_rec
            ):
                reason = (
                    "Nombre o categoría indica producto de proyecto."
                    if sig["is_project_named"]
                    else f"{sig['project_share_pct']:.0f}% venta proyecto, nunca en tienda, {sig['receipts_count']} recepción(es)."
                )
                pre_assigned[pid] = ("PROJECT", reason)
                continue

        # 4 (inicial) / 1 (estable): ARCHIVADO
        if sig["stock_qty"] <= 0 and sig["incoming_inv"] <= 0 and sig["clean_units_archive"] <= 0:
            pre_assigned[pid] = (
                "ARCHIVADO",
                "0 existencia, 0 en tránsito y 0 ventas en últimos 12 meses.",
            )
            continue

        # 5 (inicial) / 2 (estable): DESCON
        if sig["is_marked_discontinued"]:
            pre_assigned[pid] = (
                "DESCON",
                "Marcado como descontinuado/rezagado/outlet.",
            )
            continue
        if (
            sig["stock_qty"] > 0
            and sig["days_since_first_entry"] is not None
            and sig["days_since_first_entry"] >= descon_min_age
            and sig["clean_units_descon"] <= 0
        ):
            pre_assigned[pid] = (
                "DESCON",
                f"{int(round(sig['stock_qty']))} pzas en existencia, {sig['days_since_first_entry']} días desde entrada y 0 ventas en 12 meses.",
            )
            continue

        if mode == "initial_10step":
            # 6. SPEC
            if sig["is_spec_named"] or (
                sig["stock_qty"] <= 0
                and sig["incoming_inv"] <= 0
                and sig["distinct_folios_all"] <= spec_max_folios
                and sig["receipts_count"] <= spec_max_rec
                and sig["never_exhibited"]
            ):
                reason = (
                    "Clave genérica o variante especial ligada a producto base."
                    if sig["is_spec_named"]
                    else f"0 existencia, 0 tránsito, {sig['distinct_folios_all']} folio(s), {sig['receipts_count']} recepción(es) y nunca exhibido."
                )
                pre_assigned[pid] = ("SPEC", reason)
                continue

        # 7 (inicial) / 3 (estable): NEW
        if (
            sig["days_since_first_entry"] is not None
            and sig["days_since_first_entry"] < new_max_age
            and sig["clean_units_all"] < new_max_units
        ):
            pre_assigned[pid] = (
                "NEW",
                f"{sig['days_since_first_entry']} días desde entrada (<{new_max_age}d) y {int(round(sig['clean_units_all']))} pzas vendidas (<{new_max_units}).",
            )
            continue

    # Calcular modelos TOP por categoría entre productos elegibles (no pre-asignados a SERV/TALLER/PROJECT/ARCHIVADO/DESCON/SPEC/NEW)
    cat_model_units: Dict[str, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
    cat_total_units: Dict[str, float] = defaultdict(float)
    for p in products:
        pid = int(p["id"])
        sig = signals[pid]
        if pid in pre_assigned:
            continue
        if sig["current_category"] in MANUAL_FIXED_CATEGORIES and mode == "stable":
            continue
        cat_name = p["category"]
        u12 = sig["clean_units_12m"]
        if u12 > 0:
            cat_model_units[cat_name][sig["model_key"]] += u12
            cat_total_units[cat_name] += u12

    top_models_by_cat: Dict[str, Set[str]] = defaultdict(set)
    model_units_lookup: Dict[Tuple[str, str], float] = {}
    for cat_name, m_map in cat_model_units.items():
        for mk, mu in m_map.items():
            model_units_lookup[(cat_name, mk)] = mu
        eligible = sorted(
            [(mk, mu) for mk, mu in m_map.items() if mu >= top_min_model_u],
            key=lambda kv: (-kv[1], kv[0]),
        )
        if not eligible:
            continue
        total_u = cat_total_units[cat_name]
        cum = 0.0
        selected_count = 0
        for _, mu in eligible:
            selected_count += 1
            cum += mu
            if total_u > 0 and (cum / total_u * 100.0) >= top_cum_pct:
                break
        final_count = max(top_min_models, min(top_max_models, selected_count))
        for mk, _ in eligible[:final_count]:
            top_models_by_cat[cat_name].add(mk)

    # Evaluación final + reglas de frecuencia y rechazo (Sec. 5.9)
    proposals: List[Dict[str, Any]] = []
    counts_by_current: Dict[str, int] = defaultdict(int)
    counts_by_proposed: Dict[str, int] = defaultdict(int)
    db_updates: List[Tuple[str, str, str, str, int]] = []
    evaluated_count = 0
    now_ts = now_iso()

    for p in products:
        pid = int(p["id"])
        sig = signals[pid]
        cur_cat = sig["current_category"]
        counts_by_current[cur_cat] += 1

        if pid in skipped_ids:
            counts_by_proposed[cur_cat] += 1
            continue

        evaluated_count += 1
        cat_name = p["category"]
        if pid in pre_assigned:
            prop_cat, prop_reason = pre_assigned[pid]
        else:
            # 8 (inicial) / 4 (estable): TOP
            mkey = sig["model_key"]
            m_u12 = model_units_lookup.get((cat_name, mkey), 0.0)
            if mkey in top_models_by_cat.get(cat_name, set()) and sig["clean_units_12m"] >= top_min_sku_u:
                prop_cat = "TOP"
                prop_reason = (
                    f"Modelo en top {int(round(top_cum_pct))}% de {cat_name} "
                    f"({int(round(m_u12))} pzas/año) y clave con {int(round(sig['clean_units_12m']))} pzas en 12 meses."
                )
            # 9 (inicial) / 5 (estable): EXMAE
            elif (
                sig["distinct_sale_months_12m"] >= exmae_min_months
                and sig["clean_units_12m"] >= exmae_min_units
                and (sig["replenish_months_24m"] >= exmae_min_repl or sig["incoming_inv"] > 0)
            ):
                prop_cat = "EXMAE"
                prop_reason = (
                    f"Venta en {sig['distinct_sale_months_12m']} meses de 12m ({int(round(sig['clean_units_12m']))} pzas), "
                    f"resurtido en {sig['replenish_months_24m']} mes(es) en 24m"
                    + (" y existencia en tránsito." if sig["incoming_inv"] > 0 else ".")
                )
            elif sig["has_exmae_sigla"] and sig["clean_units_12m"] > 0:
                prop_cat = "EXMAE"
                prop_reason = (
                    f"Sigla de exhibición maestra vigente con {int(round(sig['clean_units_12m']))} pzas vendidas en 12 meses."
                )
            # 10 (inicial) / 6 (estable): LINE
            else:
                prop_cat = "LINE"
                prop_reason = (
                    f"Producto activo de catálogo ({int(round(sig['clean_units_12m']))} pzas en {sig['distinct_sale_months_12m']} mes(es) de 12m)."
                )

        counts_by_proposed[prop_cat] += 1
        review_due = pid in review_due_ids

        # Regla máx. 1 cambio al mes salvo salir de NEW al cumplir 60d (Sec. 5.9)
        last_chg = str(p.get("category_last_changed_at") or "")[:7]
        leaving_new_at_60d = (
            cur_cat == "NEW"
            and prop_cat != "NEW"
            and sig["days_since_first_entry"] is not None
            and sig["days_since_first_entry"] >= new_max_age
        )
        blocked_by_monthly_cap = bool(
            mode == "stable"
            and not force_repropose
            and prop_cat != cur_cat
            and last_chg == as_of_ym
            and not leaving_new_at_60d
        )
        # Regla rechazo: un cambio rechazado no se repropone hasta el siguiente ciclo mensual
        rej_ym = str(p.get("proposed_category_rejected_month") or "")[:7]
        blocked_by_rejection = bool(
            not force_repropose
            and prop_cat != cur_cat
            and p.get("proposed_category_status") == "rechazada"
            and rej_ym == as_of_ym
            and (p.get("proposed_category") or "") == prop_cat
        )

        if blocked_by_monthly_cap or blocked_by_rejection:
            continue

        changed = prop_cat != cur_cat
        if changed or review_due:
            req_dir = (cur_cat in DIRECCION_APPROVAL_CATEGORIES) or (prop_cat in DIRECCION_APPROVAL_CATEGORIES)
            unit_cost = float(p.get("cost") or 0.0)
            inv_value = round(sig["stock_qty"] * unit_cost, 2)
            proposals.append(
                {
                    "product_id": pid,
                    "sku": p["sku"],
                    "name": p["name"],
                    "category": cat_name,
                    "current_category": cur_cat,
                    "current_category_label": CREATA_CATEGORY_LABELS.get(cur_cat, cur_cat),
                    "proposed_category": prop_cat,
                    "proposed_category_label": CREATA_CATEGORY_LABELS.get(prop_cat, prop_cat),
                    "reason": (
                        f"Revisión vencida ({p.get('category_review_date')}): {prop_reason}"
                        if review_due
                        else prop_reason
                    ),
                    "stock_qty": int(round(sig["stock_qty"])),
                    "inventory_value": inv_value,
                    "requires_direccion_approval": req_dir,
                    "review_due": review_due,
                    "category_pinned": bool(p.get("category_pinned")),
                    "category_review_date": p.get("category_review_date"),
                    "proposed_status": "pendiente_comercial" if changed else "",
                }
            )

        if write_proposals:
            prop_status = "pendiente_comercial" if changed else ""
            db_updates.append((prop_cat, prop_reason, now_ts, prop_status, pid))

    if write_proposals and db_updates:
        conn.executemany(
            """
            UPDATE products
            SET proposed_category = ?,
                proposed_category_reason = ?,
                proposed_category_at = ?,
                proposed_category_status = ?
            WHERE id = ?
            """,
            db_updates,
        )

    proposals.sort(
        key=lambda x: (
            0 if x["requires_direccion_approval"] else 1,
            0 if x["review_due"] else 1,
            -x["inventory_value"],
            x["sku"],
        )
    )

    return {
        "mode": mode,
        "as_of": as_of_iso,
        "is_recalc_day": should_run_monthly_recalc(as_of, params),
        "total_products": len(products),
        "total_evaluated": evaluated_count,
        "proposals_count": len(proposals),
        "review_due_count": len(review_due_ids),
        "counts_by_current": dict(counts_by_current),
        "counts_by_proposed": dict(counts_by_proposed),
        "proposals": proposals,
    }


def _find_active_delegation_for_scope(
    conn: sqlite3.Connection,
    user: Dict[str, Any],
    scope_role: str,
) -> Optional[str]:
    uid = user.get("id")
    if not uid:
        return None
    for d in get_active_delegations(conn, int(uid)):
        if d.get("scope_role") == scope_role:
            return d.get("delegator_username")
    return None


def _has_direccion_category_authority(conn: sqlite3.Connection, user: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
    if is_system_owner(user) or can_manage_accounts(user):
        return True, None
    if has_action_permission(conn, user, "category_proposal_approve_top_exmae"):
        return True, None
    delegator = _find_active_delegation_for_scope(conn, user, "direccion")
    if delegator:
        return True, delegator
    return False, None


def _has_comercial_category_authority(conn: sqlite3.Connection, user: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
    if is_system_owner(user) or user.get("role") in ("gerente_comercial", "direccion"):
        return True, None
    if has_action_permission(conn, user, "category_proposal_confirm"):
        return True, None
    delegator = _find_active_delegation_for_scope(conn, user, "gerente_comercial")
    if delegator:
        return True, delegator
    return False, None


def _validate_spec_base_product(
    conn: sqlite3.Connection,
    product_id: Optional[int],
    base_product_id: Any,
) -> int:
    if base_product_id in (None, ""):
        raise ValidationSecurityError(
            "La categoría SPEC requiere seleccionar un producto base (`base_product_id`)."
        )
    try:
        bpid = int(base_product_id)
    except (TypeError, ValueError):
        raise ValidationSecurityError("`base_product_id` inválido.")
    if product_id is not None and bpid == int(product_id):
        raise ValidationSecurityError("Un producto SPEC no puede apuntarse a sí mismo como producto base.")
    base_row = conn.execute(
        "SELECT id, status, creata_category, archived FROM products WHERE id = ?",
        (bpid,),
    ).fetchone()
    if not base_row or int(base_row["archived"] or 0) == 1:
        raise ValidationSecurityError("El producto base indicado no existe o está inactivo.")
    base_cat = resolve_product_category(dict(base_row))
    if base_cat == "SPEC":
        raise ValidationSecurityError("El producto base de un SPEC debe ser un producto de catálogo (LINE, EXMAE o TOP).")
    return bpid


def validate_onboarding_category(
    conn: sqlite3.Connection,
    raw_category: Any,
    *,
    base_product_id: Any = None,
) -> Tuple[str, Optional[int]]:
    """Valida categoría permitida en alta de producto (DOC 4 Sec. 5.4: NEW, SPEC, PROJECT, SERV, TALLER)."""
    cat = normalize_creata_category(raw_category) if raw_category else "NEW"
    if cat not in ONBOARDING_CATEGORIES:
        raise ValidationSecurityError(
            f"En alta de producto solo se permiten: {', '.join(ONBOARDING_CATEGORIES)} (recibido: {raw_category})."
        )
    resolved_base: Optional[int] = None
    if cat == "SPEC":
        resolved_base = _validate_spec_base_product(conn, None, base_product_id)
    return cat, resolved_base


def apply_category_decision(
    conn: sqlite3.Connection,
    *,
    product_id: int,
    action: str,
    user: Dict[str, Any],
    password: Optional[str] = None,
    reason: str = "",
    new_category: Optional[str] = None,
    review_date: Optional[str] = None,
    base_product_id: Any = None,
    change_source: str = "manual_panel",
    as_of: Optional[date] = None,
) -> Dict[str, Any]:
    """Ejecuta confirmación/rechazo/aprobación/fijación manual de categoría con bitácora inalterable.

    Reglas DOC 4 (Sec. 5.3, 5.4, 5.9, 5.12):
    - Acciones: `confirm`, `approve_direccion`, `reject`, `pin`, `unpin`, `manual_set`.
    - Comercial confirma/rechaza; entradas o salidas de `TOP` y `EXMAE` requieren aprobación de Dirección.
    - Fijar a mano (`pin`) exige motivo y fecha de revisión (`YYYY-MM-DD`).
    - Cambiar a `SPEC` exige `base_product_id` válido.
    - Pasar a `ARCHIVADO` jamás activa `products.archived = 1`.
    - Toda decisión aprobada escribe en `product_category_history` (inalterable) + `audit_log`.
    """
    act = (action or "").strip().lower()
    if act not in ("confirm", "approve_direccion", "reject", "pin", "unpin", "manual_set"):
        raise ValidationSecurityError(f"Acción de categoría no válida: {action}")

    prod_row = conn.execute("SELECT * FROM products WHERE id = ?", (int(product_id),)).fetchone()
    if not prod_row:
        raise ValidationSecurityError(f"Producto #{product_id} no encontrado.")
    prod = dict(prod_row)

    ok_com, on_behalf_com = _has_comercial_category_authority(conn, user)
    ok_dir, on_behalf_dir = _has_direccion_category_authority(conn, user)
    if not (ok_com or ok_dir):
        raise PermissionDeniedError("Tu rol no tiene permiso para gestionar categorías de productos.")

    if not verify_personal_password(user, password):
        raise AuthenticationFailedError("Contraseña personal incorrecta para confirmar este cambio de categoría.")
    clean_reason = validate_reason(reason)

    as_of = as_of or get_as_of_date(conn)
    as_of_iso = as_of.isoformat()
    as_of_ym = as_of_iso[:7]
    now = now_iso()

    old_cat = resolve_product_category(prod)
    proposed_cat = normalize_creata_category(prod.get("proposed_category"))
    on_behalf = on_behalf_dir or on_behalf_com

    if act == "unpin":
        conn.execute(
            "UPDATE products SET category_pinned = 0, category_pin_reason = '', category_review_date = NULL WHERE id = ?",
            (int(product_id),),
        )
        record_audit(
            conn,
            user=user,
            entity_type="product",
            entity_id=int(product_id),
            product_id=int(product_id),
            field_name="category_pinned",
            old_value=int(prod.get("category_pinned") or 0),
            new_value=0,
            reason=clean_reason,
            on_behalf_of=on_behalf,
        )
        return {"ok": True, "product_id": int(product_id), "action": "unpin", "creata_category": old_cat, "category_pinned": False}

    if act == "reject":
        if not proposed_cat:
            raise ValidationSecurityError("Este producto no tiene una categoría propuesta pendiente.")
        conn.execute(
            """
            UPDATE products
            SET proposed_category_status = 'rechazada',
                proposed_category_rejected_month = ?
            WHERE id = ?
            """,
            (as_of_ym, int(product_id)),
        )
        record_audit(
            conn,
            user=user,
            entity_type="product",
            entity_id=int(product_id),
            product_id=int(product_id),
            field_name="proposed_category_status",
            old_value=prod.get("proposed_category_status") or "",
            new_value=f"rechazada:{proposed_cat}({as_of_ym})",
            reason=clean_reason,
            on_behalf_of=on_behalf,
        )
        return {
            "ok": True,
            "product_id": int(product_id),
            "action": "reject",
            "creata_category": old_cat,
            "proposed_category": proposed_cat,
            "proposed_category_status": "rechazada",
            "rejected_month": as_of_ym,
        }

    # Determinar categoría destino
    if act in ("confirm", "approve_direccion"):
        target_cat = normalize_creata_category(new_category) if new_category else proposed_cat
        if not target_cat:
            raise ValidationSecurityError("Este producto no tiene una categoría propuesta para confirmar.")
    else:
        target_cat = normalize_creata_category(new_category) if new_category else old_cat
        if not target_cat:
            raise ValidationSecurityError(f"Categoría destino no válida: {new_category}")

    touches_top_exmae = (old_cat in DIRECCION_APPROVAL_CATEGORIES) or (target_cat in DIRECCION_APPROVAL_CATEGORIES)
    changed_cat = target_cat != old_cat

    # Validar pin: exige fecha de revisión válida (Sec. 5.3)
    clean_rev_date: Optional[str] = None
    if act == "pin":
        raw_rev = (review_date or "").strip()[:10]
        if not raw_rev or not parse_date(raw_rev):
            raise ValidationSecurityError(
                "Fijar una categoría a mano requiere una fecha de revisión válida (YYYY-MM-DD)."
            )
        clean_rev_date = raw_rev

    # Validar SPEC -> base_product_id obligatorio
    resolved_base_id = prod.get("base_product_id")
    if target_cat == "SPEC":
        cand_base = base_product_id if base_product_id is not None else resolved_base_id
        resolved_base_id = _validate_spec_base_product(conn, int(product_id), cand_base)
    elif base_product_id is not None and str(base_product_id).strip() == "":
        resolved_base_id = None

    # Doble aprobación obligatoria cuando toca TOP o EXMAE (Sec. 5.9 y 5.12 #8)
    if act == "approve_direccion" and not ok_dir:
        raise PermissionDeniedError("Solo Dirección puede aprobar cambios de categoría que involucren TOP o EXMAE.")

    if act == "confirm" and changed_cat and touches_top_exmae and not ok_dir:
        conn.execute(
            """
            UPDATE products
            SET proposed_category = ?,
                proposed_category_status = 'pendiente_direccion'
            WHERE id = ?
            """,
            (target_cat, int(product_id)),
        )
        record_audit(
            conn,
            user=user,
            entity_type="product",
            entity_id=int(product_id),
            product_id=int(product_id),
            field_name="proposed_category_status",
            old_value=prod.get("proposed_category_status") or "pendiente_comercial",
            new_value=f"pendiente_direccion:{old_cat}->{target_cat}",
            reason=clean_reason,
            on_behalf_of=on_behalf,
        )
        return {
            "ok": True,
            "product_id": int(product_id),
            "action": "confirm",
            "applied": False,
            "requires_direccion_approval": True,
            "creata_category": old_cat,
            "proposed_category": target_cat,
            "proposed_category_status": "pendiente_direccion",
        }

    if act in ("pin", "manual_set") and changed_cat and touches_top_exmae and not ok_dir:
        raise PermissionDeniedError(
            "Los cambios que involucran TOP o EXMAE requieren aprobación de Dirección."
        )

    # Aplicar cambio aprobado (mantiene espejo en `status` e `is_top_manual`; NUNCA toca `archived`)
    legacy_status, _ = map_category_to_legacy_status(
        target_cat,
        current_status=str(prod.get("status") or ""),
    )
    # Conservar is_top_manual únicamente cuando entra a TOP; limpiar si sale de TOP
    eff_is_top_manual = 1 if target_cat == "TOP" else (None if old_cat == "TOP" else prod.get("is_top_manual"))

    updates: Dict[str, Any] = {
        "creata_category": target_cat,
        "status": legacy_status,
        "is_top_manual": eff_is_top_manual,
        "base_product_id": resolved_base_id,
    }
    if changed_cat:
        updates["category_last_changed_at"] = as_of_iso
        updates["proposed_category_status"] = "aprobada"
        updates["proposed_category_rejected_month"] = None
        if target_cat == "DESCON" and not prod.get("rezagado_start_date"):
            updates["rezagado_start_date"] = as_of_iso
        elif target_cat == "NEW" and not prod.get("trial_start_date"):
            updates["trial_start_date"] = as_of_iso
        elif target_cat == "ARCHIVADO" and not prod.get("baja_date"):
            updates["baja_date"] = as_of_iso
    if act == "pin":
        updates["category_pinned"] = 1
        updates["category_pin_reason"] = clean_reason
        updates["category_review_date"] = clean_rev_date

    set_clause = ", ".join(f"{col} = ?" for col in updates)
    conn.execute(
        f"UPDATE products SET {set_clause} WHERE id = ?",
        list(updates.values()) + [int(product_id)],
    )

    valid_source = (
        change_source
        if change_source in ("calculo_mensual", "new_60d", "carga_inicial", "manual_panel", "sync_odoo", "migracion")
        else "manual_panel"
    )
    proposed_by = "sistema" if act in ("confirm", "approve_direccion") else user["username"]
    confirmed_by = user["username"] if act == "confirm" else None
    approved_by = user["username"]

    if changed_cat or act == "pin":
        conn.execute(
            """
            INSERT INTO product_category_history (
                product_id, changed_at, old_category, new_category,
                reason, proposed_by, confirmed_by, approved_by, change_source, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(product_id),
                as_of_iso,
                old_cat,
                target_cat,
                clean_reason,
                proposed_by,
                confirmed_by,
                approved_by,
                valid_source,
                now,
            ),
        )

    record_audit(
        conn,
        user=user,
        entity_type="product",
        entity_id=int(product_id),
        product_id=int(product_id),
        field_name="creata_category",
        old_value=old_cat,
        new_value=target_cat,
        reason=clean_reason,
        on_behalf_of=on_behalf,
    )

    return {
        "ok": True,
        "product_id": int(product_id),
        "action": act,
        "applied": True,
        "old_category": old_cat,
        "creata_category": target_cat,
        "legacy_status": legacy_status,
        "category_pinned": bool(updates.get("category_pinned", prod.get("category_pinned"))),
        "category_review_date": updates.get("category_review_date", prod.get("category_review_date")),
        "base_product_id": resolved_base_id,
    }


def get_product_category_history(
    conn: sqlite3.Connection,
    product_id: int,
    *,
    limit: int = 50,
) -> List[Dict[str, Any]]:
    """Devuelve la bitácora inalterable de cambios de categoría para un producto (Sec. 5.9)."""
    rows = conn.execute(
        """
        SELECT id, product_id, changed_at, old_category, new_category,
               reason, proposed_by, confirmed_by, approved_by, change_source, created_at
        FROM product_category_history
        WHERE product_id = ?
        ORDER BY id DESC
        LIMIT ?
        """,
        (int(product_id), max(1, min(int(limit), 200))),
    ).fetchall()
    return [dict(r) for r in rows]


def import_initial_categories_xlsx(
    conn: sqlite3.Connection,
    file_bytes: bytes,
    *,
    dry_run: bool = True,
    as_of: Optional[date] = None,
) -> Dict[str, Any]:
    """Carga inicial del Excel `Catalogo categorizado CREATA` como `proposed_category` (Sec. 5.10).

    Nunca escribe directamente en `creata_category`; todas las filas entran como propuestas
    pendientes de revisión por Comercial / Dirección. Claves activas ausentes del Excel
    quedan propuestas como `NEW` si no tienen categoría vigente.
    """
    if not file_bytes:
        raise ValidationSecurityError("El archivo Excel está vacío.")

    import openpyxl

    try:
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
    except Exception as exc:
        raise ValidationSecurityError("El archivo no es un Excel (.xlsx) válido.") from exc

    try:
        target_ws = None
        for ws in wb.worksheets:
            if _norm(ws.title) == "catalogo":
                target_ws = ws
                break
        if target_ws is None:
            target_ws = wb.active
        raw_rows = [list(r) for r in target_ws.iter_rows(values_only=True)]
    finally:
        wb.close()

    sku_idx = cat_idx = reason_idx = None
    header_row_idx = None
    for ridx, row in enumerate(raw_rows[:20]):
        headers = [_norm(c) for c in row]
        for idx, h in enumerate(headers):
            if sku_idx is None and h in ("clave", "sku", "codigo", "clave producto", "codigo producto"):
                sku_idx = idx
            elif cat_idx is None and h in ("categoria", "categoria creata", "creata_category", "codigo categoria"):
                cat_idx = idx
            elif reason_idx is None and h in ("motivo", "razon", "regla", "nota", "observacion"):
                reason_idx = idx
        if sku_idx is not None and cat_idx is not None:
            header_row_idx = ridx
            break

    if header_row_idx is None or sku_idx is None or cat_idx is None:
        raise ValidationSecurityError(
            "El Excel debe contener las columnas 'Clave' (o SKU) y 'Categoría' en la hoja Catalogo."
        )

    db_prods = rows_to_dicts(
        conn.execute(
            "SELECT id, sku, name, status, creata_category, is_top_manual, base_product_id, category, category_pinned FROM products WHERE archived = 0"
        ).fetchall()
    )
    by_sku = {str(p["sku"]).strip().upper(): p for p in db_prods}

    matched = 0
    would_propose = 0
    unmatched_skus: List[str] = []
    invalid_rows: List[Dict[str, Any]] = []
    by_proposed_cat: Dict[str, int] = defaultdict(int)
    seen_pids: Set[int] = set()
    updates: List[Tuple[str, str, str, str, int]] = []
    now_ts = now_iso()

    for rnum, row in enumerate(raw_rows[header_row_idx + 1 :], start=header_row_idx + 2):
        raw_sku = row[sku_idx] if sku_idx < len(row) else None
        if raw_sku is None:
            continue
        sku = str(int(raw_sku)) if isinstance(raw_sku, float) and raw_sku.is_integer() else str(raw_sku).strip().upper()
        if not sku:
            continue
        raw_cat = row[cat_idx] if cat_idx < len(row) else None
        norm_cat = normalize_creata_category(raw_cat)
        if not norm_cat:
            invalid_rows.append({"row": rnum, "sku": sku, "raw_category": str(raw_cat or "")})
            continue
        prod = by_sku.get(sku)
        if not prod:
            unmatched_skus.append(sku)
            continue

        matched += 1
        pid = int(prod["id"])
        seen_pids.add(pid)
        by_proposed_cat[norm_cat] += 1
        cur_cat = resolve_product_category(prod)
        raw_reason = str(row[reason_idx]).strip() if (reason_idx is not None and reason_idx < len(row) and row[reason_idx] is not None) else ""
        reason_txt = raw_reason or f"Carga inicial Excel catálogo categorizado ({norm_cat})."
        prop_status = "pendiente_comercial" if norm_cat != cur_cat else ""
        if norm_cat != cur_cat:
            would_propose += 1
        updates.append((norm_cat, reason_txt, now_ts, prop_status, pid))

    # Claves activas ausentes del Excel sin categoría vigente -> proponer NEW (Sec. 5.10)
    missing_from_excel_new = 0
    for p in db_prods:
        pid = int(p["id"])
        if pid in seen_pids:
            continue
        if not p.get("creata_category"):
            missing_from_excel_new += 1
            updates.append(("NEW", "Clave no incluida en carga inicial; entra como NEW para primera evaluación.", now_ts, "pendiente_comercial", pid))

    if not dry_run and updates:
        conn.executemany(
            """
            UPDATE products
            SET proposed_category = ?,
                proposed_category_reason = ?,
                proposed_category_at = ?,
                proposed_category_status = ?
            WHERE id = ?
            """,
            updates,
        )

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "matched": matched,
        "would_propose": would_propose,
        "applied_proposals": 0 if dry_run else len(updates),
        "missing_from_excel_as_new": missing_from_excel_new,
        "unmatched_count": len(unmatched_skus),
        "unmatched_skus": unmatched_skus[:100],
        "invalid_count": len(invalid_rows),
        "invalid_rows": invalid_rows[:50],
        "by_proposed_category": dict(by_proposed_cat),
        "as_of": (as_of or get_as_of_date(conn)).isoformat(),
    }
