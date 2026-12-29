"""Rutas de Inicio, Panel Maestro, Ficha de producto, Edición/Deshacer, Vistas,
Alta de producto, Comentarios, Exportación Excel con 2 fotos y Sincronización de fotos.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import unicodedata
import uuid
from collections import defaultdict
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from flask import Blueprint, Response, abort, current_app, g, request, send_file

from connectors.odoo_adapter import get_odoo_adapter
from db import get_param, load_parameters_map, now_iso, today_iso
from engines import (
    CREATA_CATEGORIES,
    CREATA_CATEGORY_LABELS,
    DIRECCION_APPROVAL_CATEGORIES,
    load_param_resolver,
    parse_date,
)
from engines.category_engine import (
    INTERNAL_STOCK_LOCATION_TYPES,
    apply_category_decision,
    compute_category_proposals,
    get_product_category_history,
    import_initial_categories_xlsx,
    map_category_to_legacy_status,
    normalize_creata_category,
    resolve_product_category,
    validate_onboarding_category,
)
from engines.discount_engine import DiscountOverrideRequired, validate_discount_assignment
from engines.pipeline import (
    get_product_detail as engine_get_product_detail,
    load_cached_panel,
    recompute_products_incremental,
)
from routes import (
    _CACHE_LOCK,
    _COLUMNS_CACHE,
    auth_required,
    cached_json_ok,
    get_cached_panel_rows,
    get_cached_pipeline,
    get_db,
    get_db_state_stamp,
    invalidate_caches,
    json_ok,
    trigger_recompute,
)
from security import (
    ROLES,
    PermissionDeniedError,
    ValidationSecurityError,
    authorize_action,
    authorize_field_edit,
    check_system_owner,
    get_active_delegations,
    get_all_role_permissions,
    get_field_access_for_user,
    has_action_permission,
    is_system_owner,
    record_audit,
    record_bulk_audit,
    sanitize_payload_for_user,
)
from services.excel_service import export_panel_to_excel
from services.github_photos import get_photo_index

panel_bp = Blueprint("panel_api", __name__)

# Pila de deshacer en memoria por usuario (solo para cambios no protegidos de la sesión)
_UNDO_STACK: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
_UNDO_LOCK = threading.Lock()


def _parse_custom_perms(user: Dict[str, Any]) -> Dict[str, Any]:
    raw_custom = user.get("custom_permissions_json")
    if isinstance(raw_custom, dict):
        return raw_custom
    if isinstance(raw_custom, str) and raw_custom.strip():
        try:
            parsed = json.loads(raw_custom)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def _user_hides_financials(conn: sqlite3.Connection, user: Dict[str, Any]) -> bool:
    """Respeta `capabilities.hide_financials` desde `role_permissions` (y overrides de usuario)."""
    role = user.get("role", "")
    if role == "gerente_tienda":
        return True
    role_perms = get_all_role_permissions(conn)
    caps = ((role_perms.get(role) or {}).get("capabilities")) or {}
    hide_fin = bool(caps.get("hide_financials", False))
    custom = _parse_custom_perms(user)
    if isinstance(custom.get("hide_financials"), bool):
        hide_fin = custom["hide_financials"]
    return hide_fin


def _user_own_store_only(conn: sqlite3.Connection, user: Dict[str, Any]) -> bool:
    """Respeta `capabilities.own_store_only` desde `role_permissions` (y overrides de usuario)."""
    role = user.get("role", "")
    if role == "gerente_tienda":
        return True
    role_perms = get_all_role_permissions(conn)
    caps = ((role_perms.get(role) or {}).get("capabilities")) or {}
    own_only = bool(caps.get("own_store_only", False))
    custom = _parse_custom_perms(user)
    if isinstance(custom.get("own_store_only"), bool):
        own_only = custom["own_store_only"]
    return own_only

# Caché en memoria del índice de telas (se reconstruye automáticamente cuando cambia la BD)
_FABRIC_INDEX_CACHE: Dict[str, Any] = {"key": None, "data": None}
_FABRIC_NAME_PREFIXES = ("maq artell ", "maqaco ", "maqfor ", "maqfar ", "maq ", "telfor ", "tela ")
_FABRIC_NAME_SUFFIXES = (" tela descontinuada", " tela descontinuad", " descontinuada")


def _norm_fabric_text(text: Any) -> str:
    raw = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", " ", raw).strip()


def _clean_fabric_catalog_name(name: Any) -> str:
    cleaned = _norm_fabric_text(name)
    for pref in _FABRIC_NAME_PREFIXES:
        if cleaned.startswith(pref):
            cleaned = cleaned[len(pref):].strip()
    for suf in _FABRIC_NAME_SUFFIXES:
        if cleaned.endswith(suf):
            cleaned = cleaned[: -len(suf)].strip()
    return cleaned


def _is_fabric_category(category: Any) -> bool:
    return _norm_fabric_text(category) in ("telas", "tela")


_SWATCH_CHAR_PREFIXES: Tuple[Tuple[str, str], ...] = (
    ("tela:", "tela"),
    ("madera:", "madera"),
    ("acabado:", "acabado"),
    ("material:", "material"),
)


def _get_fabric_index(conn: sqlite3.Connection) -> Dict[str, Any]:
    """Construye y cachea el índice de productos de telas/maderas/acabados/materiales keyed por estado de BD."""
    db_list = conn.execute("PRAGMA database_list;").fetchall()
    db_file = str(db_list[0][2] or "") if db_list else ""
    cache_key = (db_file, get_db_state_stamp(conn))
    with _CACHE_LOCK:
        if _FABRIC_INDEX_CACHE.get("key") == cache_key and _FABRIC_INDEX_CACHE.get("data") is not None:
            return _FABRIC_INDEX_CACHE["data"]

    rows = conn.execute(
        """
        SELECT p.id, p.sku, p.supplier_sku, p.photo_key, p.name, p.model_name,
               p.cost, s.name AS supplier_name,
               COALESCE(SUM(CASE WHEN l.is_sellable = 1 THEN COALESCE(ib.qty_physical, 0) - COALESCE(ib.qty_reserved, 0) ELSE 0 END), 0) AS stock_avail
        FROM products p
        LEFT JOIN suppliers s ON s.id = p.supplier_id
        LEFT JOIN inventory_balances ib ON ib.product_id = p.id
        LEFT JOIN locations l ON l.id = ib.location_id
        WHERE p.archived = 0
          AND LOWER(TRIM(COALESCE(p.category, ''))) IN ('telas', 'tela', 'maderas', 'madera', 'acabados', 'acabado', 'materiales', 'material')
        GROUP BY p.id
        ORDER BY p.name
        """
    ).fetchall()

    by_exact: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    items: List[Dict[str, Any]] = []
    for r in rows:
        full_norm = _norm_fabric_text(r["name"])
        clean_norm = _clean_fabric_catalog_name(r["name"])
        entry = {
            "id": int(r["id"]),
            "sku": r["sku"],
            "supplier_sku": r["supplier_sku"],
            "photo_key": r["photo_key"],
            "name": r["name"],
            "model_name": r["model_name"] or "",
            "supplier_name": r["supplier_name"] or "",
            "cost": round(float(r["cost"] or 0.0), 2),
            "stock_available_total": round(max(0.0, float(r["stock_avail"] or 0.0)), 1),
        }
        items.append(entry)
        for k in {full_norm, clean_norm}:
            if k:
                by_exact[k].append(entry)

    index_data = {"by_exact": dict(by_exact), "items": items}
    with _CACHE_LOCK:
        _FABRIC_INDEX_CACHE["key"] = cache_key
        _FABRIC_INDEX_CACHE["data"] = index_data
    return index_data


def _get_related_fabrics_for_product(
    conn: sqlite3.Connection,
    *,
    product_id: int,
    user: Dict[str, Any],
    max_items: int = 8,
) -> Tuple[List[str], List[Dict[str, Any]]]:
    """Devuelve las características de tela/madera/acabado/material declaradas y sus muestras vinculadas
    (desde catálogo `products` o muestrario Drive `4. TELAS` / `5. MADERAS` / `6. MATERIALES` / `3. TELA - MADERA`,
    con D3 estricto).
    """
    row = conn.execute(
        """
        SELECT p.category, p.characteristics_json, COALESCE(s.name, '') AS supplier_name
        FROM products p
        LEFT JOIN suppliers s ON s.id = p.supplier_id
        WHERE p.id = ?
        """,
        (int(product_id),),
    ).fetchone()
    if not row or _is_fabric_category(row["category"]):
        return [], []

    prod_supplier_name = str(row["supplier_name"] or "").strip()
    raw_chars = row["characteristics_json"] or "[]"
    try:
        chars = json.loads(raw_chars)
    except Exception:
        chars = []
    if not isinstance(chars, list):
        chars = []

    declared_specs: List[Tuple[str, str]] = []
    declared_labels: List[str] = []
    seen_specs: set[Tuple[str, str]] = set()
    for ch in chars:
        if not isinstance(ch, str):
            continue
        s = ch.strip()
        s_norm = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii").lower()
        for prefix, kind in _SWATCH_CHAR_PREFIXES:
            if s_norm.startswith(prefix):
                val = s.split(":", 1)[1].strip()
                key_pair = (kind, _norm_fabric_text(val))
                if val and key_pair[1] and key_pair not in seen_specs:
                    seen_specs.add(key_pair)
                    declared_specs.append((kind, val))
                    label = val if kind == "tela" else f"{kind.capitalize()}: {val}"
                    declared_labels.append(label)
                break

    if not declared_specs:
        return [], []

    idx = _get_fabric_index(conn)
    by_exact = idx["by_exact"]
    photo_idx = get_photo_index()
    lookup_swatch = getattr(photo_idx, "lookup_swatch_url", None)

    matched_entries: List[Tuple[str, str, Optional[Dict[str, Any]], Optional[str]]] = []
    seen_prod_ids: set[int] = set()
    for kind, val in declared_specs:
        if len(matched_entries) >= max_items:
            break
        ntv = _norm_fabric_text(val)
        if not ntv:
            continue
        catalog_hits = by_exact.get(ntv) or []
        added_catalog = False
        for f in catalog_hits:
            if f["id"] not in seen_prod_ids:
                seen_prod_ids.add(f["id"])
                matched_entries.append((kind, val, f, None))
                added_catalog = True
                if len(matched_entries) >= max_items:
                    break
        if not added_catalog and callable(lookup_swatch):
            sw_url = lookup_swatch(val, kind=kind, supplier_name=prod_supplier_name)
            if sw_url:
                matched_entries.append((kind, val, None, sw_url))

    # Si el producto declara tanto `tela:` como `madera:`, buscar también combinación en `3. TELA - MADERA`
    telas_vals = [v for k, v in declared_specs if k == "tela"]
    maderas_vals = [v for k, v in declared_specs if k == "madera"]
    if telas_vals and maderas_vals and callable(lookup_swatch) and len(matched_entries) < max_items:
        for t_val in telas_vals:
            for m_val in maderas_vals:
                if len(matched_entries) >= max_items:
                    break
                combo_url = lookup_swatch(
                    t_val,
                    kind="tela_madera",
                    secondary_name=m_val,
                    supplier_name=prod_supplier_name,
                )
                if combo_url:
                    matched_entries.append(("tela_madera", f"{t_val} - {m_val}", None, combo_url))
            if len(matched_entries) >= max_items:
                break

    if not matched_entries:
        return declared_labels, []

    is_store = _user_own_store_only(conn, user)
    own_store_id = int(user["store_id"]) if (is_store and user.get("store_id")) else None
    cost_access = get_field_access_for_user(conn, user, "cost")
    hide_financials = _user_hides_financials(conn, user)
    can_see_cost = (not is_store) and (not hide_financials) and bool(cost_access.get("visible", True))

    catalog_pids = [f["id"] for _, _, f, _ in matched_entries if f is not None]
    own_stock_map: Dict[int, float] = {}
    if own_store_id is not None and catalog_pids:
        ph = ",".join("?" for _ in catalog_pids)
        srows = conn.execute(
            f"""
            SELECT ib.product_id,
                   COALESCE(SUM(COALESCE(ib.qty_physical, 0) - COALESCE(ib.qty_reserved, 0)), 0) AS qty
            FROM inventory_balances ib
            JOIN locations l ON l.id = ib.location_id
            WHERE ib.product_id IN ({ph}) AND l.store_id = ? AND l.is_sellable = 1
            GROUP BY ib.product_id
            """,
            (*catalog_pids, own_store_id),
        ).fetchall()
        own_stock_map = {int(sr["product_id"]): round(max(0.0, float(sr["qty"] or 0.0)), 1) for sr in srows}

    out: List[Dict[str, Any]] = []
    seen_swatch_urls: set[str] = set()
    for kind, val, f, swatch_only_url in matched_entries:
        if f is not None:
            pinfo = photo_idx.get_photos_for_product(
                f["sku"],
                photo_key=f.get("photo_key"),
                supplier_sku=f.get("supplier_sku"),
                product_name=f["name"],
                auto_sync=False,
            ) or {}
            photo_url = pinfo.get("finish_photo_url") or pinfo.get("product_photo_url")
            if not photo_url and callable(lookup_swatch):
                photo_url = lookup_swatch(
                    val,
                    kind=kind,
                    supplier_name=f["supplier_name"] or prod_supplier_name,
                )
            item: Dict[str, Any] = {
                "id": f["id"],
                "sku": f["sku"],
                "name": f["name"],
                "supplier_name": f["supplier_name"],
                "photo_url": photo_url,
                "kind": kind,
            }
            if is_store:
                item["own_store_stock"] = own_stock_map.get(f["id"], 0.0) if own_store_id is not None else 0.0
            else:
                item["stock_available_total"] = f["stock_available_total"]
                if can_see_cost:
                    item["supplier_cost"] = f["cost"]
            if photo_url:
                seen_swatch_urls.add(photo_url)
            out.append(item)
        elif swatch_only_url and swatch_only_url not in seen_swatch_urls:
            seen_swatch_urls.add(swatch_only_url)
            out.append(
                {
                    "id": None,
                    "sku": "",
                    "name": val,
                    "supplier_name": prod_supplier_name,
                    "photo_url": swatch_only_url,
                    "kind": kind,
                }
            )

    return declared_labels, out

# Mapeo entre claves de campo enviadas por la UI y columnas en BD + permiso de security.py
EDIT_FIELD_MAP: Dict[str, Tuple[str, str]] = {
    # ui_field: (security_field, db_column)
    "order_qty": ("manual_order_qty", "manual_order_qty"),
    "manual_order_qty": ("manual_order_qty", "manual_order_qty"),
    "next_discount_pct": ("manual_discount_pct", "manual_discount_pct"),
    "manual_discount_pct": ("manual_discount_pct", "manual_discount_pct"),
    "min_order_qty": ("min_order_qty", "min_order_qty"),
    "order_multiple": ("order_multiple", "order_multiple"),
    "supplier_sku": ("supplier_sku", "supplier_sku"),
    "dimensions": ("dimensions", "dimensions"),
    "measures": ("dimensions", "dimensions"),
    "simplified_min_qty": ("simplified_min_qty", "simplified_min_qty"),
    "simplified_max_qty": ("simplified_max_qty", "simplified_max_qty"),
    "supplier_cost": ("cost", "cost"),
    "cost": ("cost", "cost"),
    "list_price": ("list_price", "list_price"),
    "cbm": ("cbm", "cbm"),
    "production_days": ("production_days", "production_days"),
    "status": ("status", "status"),
    "format": ("allowed_formats_json", "allowed_formats_json"),
    "allowed_formats_json": ("allowed_formats_json", "allowed_formats_json"),
    "city": ("allowed_cities_json", "allowed_cities_json"),
    "allowed_cities_json": ("allowed_cities_json", "allowed_cities_json"),
    "is_top_manual": ("is_top_manual", "is_top_manual"),
    "replaces_product_id": ("replaces_product_id", "replaces_product_id"),
    "characteristics": ("characteristics_json", "characteristics_json"),
    "characteristics_json": ("characteristics_json", "characteristics_json"),
    "set_code": ("set_number", "set_number"),
    "set_number": ("set_number", "set_number"),
    "set_role": ("set_role", "set_role"),
    "set_qty_per_set": ("set_qty_per_set", "set_qty_per_set"),
}

VALID_STATUSES = {
    "Candidato",
    "Prueba",
    "Maestra",
    "Complemento",
    "Bajo pedido",
    "Rezagado",
    "Outlet",
    "Sustituto",
    "Baja",
    "Sin definir",
}

PANEL_COLUMNS_CATALOG: List[Dict[str, Any]] = [
    # Bloque Producto
    {"key": "photos", "label": "Fotos", "block": "Producto", "default_visible": True, "type": "photos"},
    {"key": "sku", "label": "Clave", "block": "Producto", "default_visible": False, "type": "text"},
    {"key": "name", "label": "Producto y clave", "block": "Producto", "default_visible": True, "type": "text"},
    {"key": "supplier_name", "label": "Proveedor", "block": "Producto", "default_visible": True, "type": "text"},
    {"key": "is_top", "label": "Top", "block": "Producto", "default_visible": True, "type": "bool", "security_field": "is_top_manual"},
    {"key": "alerts", "label": "Alertas y semáforo", "block": "Producto", "default_visible": True, "type": "semaphore"},
    {"key": "category", "label": "Categoría", "block": "Producto", "default_visible": False, "type": "text"},
    {"key": "subcategory", "label": "Subcategoría", "block": "Producto", "default_visible": False, "type": "text"},
    {"key": "top_subcategory", "label": "Subcategoría de Top", "block": "Producto", "default_visible": False, "type": "text"},
    {"key": "model", "label": "Modelo", "block": "Producto", "default_visible": False, "type": "text"},
    {"key": "collection", "label": "Colección", "block": "Producto", "default_visible": False, "type": "text"},
    {"key": "set_code", "label": "Número de set", "block": "Producto", "default_visible": False, "type": "text", "security_field": "set_number"},
    {"key": "set_role", "label": "Rol en set", "block": "Producto", "default_visible": False, "type": "text", "security_field": "set_role"},
    {"key": "complete_sets_available", "label": "Sets completos disponibles", "block": "Producto", "default_visible": False, "type": "number", "align": "right"},
    {"key": "characteristics", "label": "Características", "block": "Producto", "default_visible": False, "type": "text", "security_field": "characteristics_json"},
    {"key": "supplier_type", "label": "Nacional o importado", "block": "Producto", "default_visible": False, "type": "text"},
    {"key": "supplier_sku", "label": "Clave de proveedor", "block": "Producto", "default_visible": False, "type": "text", "security_field": "supplier_sku"},
    {"key": "payment_terms", "label": "Condición de pago", "block": "Producto", "default_visible": False, "type": "text", "security_field": "supplier_payment_terms"},
    {"key": "production_days", "label": "Días de producción", "block": "Producto", "default_visible": False, "type": "number", "align": "right", "security_field": "production_days"},
    {"key": "freight_days", "label": "Días de flete", "block": "Producto", "default_visible": False, "type": "number", "align": "right"},
    {"key": "lead_time_days", "label": "Tiempo de entrega (días)", "block": "Producto", "default_visible": False, "type": "number", "align": "right"},
    {"key": "measures", "label": "Medidas", "block": "Producto", "default_visible": False, "type": "text", "security_field": "dimensions"},
    {"key": "cbm", "label": "CBM pieza", "block": "Producto", "default_visible": False, "type": "number", "align": "right", "security_field": "cbm"},
    {"key": "performance_label", "label": "Etiqueta de desempeño", "block": "Producto", "default_visible": False, "type": "text"},
    {"key": "certified", "label": "Dato certificado", "block": "Producto", "default_visible": False, "type": "bool"},
    {"key": "comments_count", "label": "Comentarios", "block": "Producto", "default_visible": False, "type": "number", "align": "right"},
    # Bloque Exhibición
    {"key": "exhibition_stores_allowed", "label": "Tiendas permitidas", "block": "Exhibición", "default_visible": True, "type": "text", "security_field": "allowed_formats_json"},
    {"key": "exhibition_stores_on_floor", "label": "Tiendas en piso", "block": "Exhibición", "default_visible": False, "type": "text"},
    {"key": "status", "label": "Estatus", "block": "Exhibición", "default_visible": True, "type": "text", "security_field": "status"},
    {"key": "days_on_floor_no_sale", "label": "Días en piso sin venta", "block": "Exhibición", "default_visible": True, "type": "number", "align": "right"},
    {"key": "days_without_display", "label": "Días en almacén sin exhibirse", "block": "Exhibición", "default_visible": True, "type": "number", "align": "right"},
    {"key": "unexhibited_money_stopped", "label": "Dinero detenido sin exhibir (sin IVA)", "block": "Exhibición", "default_visible": False, "type": "currency", "align": "right", "hide_for_store": True},
    {"key": "format", "label": "Formato de tienda", "block": "Exhibición", "default_visible": False, "type": "text", "security_field": "allowed_formats_json"},
    {"key": "city", "label": "Ciudad", "block": "Exhibición", "default_visible": False, "type": "text", "security_field": "allowed_cities_json"},
    {"key": "replaces_product_sku", "label": "Sustituye a", "block": "Exhibición", "default_visible": False, "type": "text", "security_field": "replaces_product_id"},
    {"key": "first_exhibition_date", "label": "Fecha primera exhibición", "block": "Exhibición", "default_visible": False, "type": "text"},
    {"key": "trial_start_date", "label": "Inicio de prueba", "block": "Exhibición", "default_visible": False, "type": "text"},
    {"key": "rezagado_start_date", "label": "Inicio rezagado", "block": "Exhibición", "default_visible": False, "type": "text"},
    {"key": "baja_date", "label": "Fecha de baja", "block": "Exhibición", "default_visible": False, "type": "text"},
    # Bloque Venta
    {"key": "sales_6m", "label": "Venta últimos 6 meses y promedio", "block": "Venta", "default_visible": True, "type": "sales_6m", "align": "right"},
    {"key": "avg_monthly_sales", "label": "Promedio mensual", "block": "Venta", "default_visible": False, "type": "number", "align": "right"},
    {"key": "units_6m_clean", "label": "Unidades limpias 6 meses", "block": "Venta", "default_visible": False, "type": "number", "align": "right"},
    {"key": "units_12m_clean", "label": "Unidades limpias 12 meses", "block": "Venta", "default_visible": False, "type": "number", "align": "right"},
    {"key": "units_per_exhibited_month", "label": "Piezas / mes exhibido", "block": "Venta", "default_visible": True, "type": "text", "align": "right"},
    {"key": "pieces_per_month_exhibited_12m", "label": "Piezas / mes exhibido 12m", "block": "Venta", "default_visible": False, "type": "text", "align": "right"},
    {"key": "avg_sale_discount_pct", "label": "Descuento promedio venta", "block": "Venta", "default_visible": True, "type": "percent", "align": "right"},
    {"key": "sales_base_discount_units", "label": "Venta descuento base", "block": "Venta", "default_visible": False, "type": "number", "align": "right"},
    {"key": "sales_aggressive_discount_units", "label": "Venta descuento agresivo", "block": "Venta", "default_visible": False, "type": "number", "align": "right"},
    {"key": "b2b_units_12m", "label": "Venta proyecto 12m", "block": "Venta", "default_visible": False, "type": "number", "align": "right"},
    {"key": "margin_generated_12m", "label": "Margen generado 12m (sin IVA)", "block": "Venta", "default_visible": False, "type": "currency", "align": "right", "hide_for_store": True},
    {"key": "rotation_label", "label": "Etiqueta de rotación", "block": "Venta", "default_visible": False, "type": "text"},
    {"key": "analysis_label", "label": "Etiqueta análisis comercial", "block": "Venta", "default_visible": False, "type": "text"},
    {"key": "analysis_short", "label": "Análisis comercial", "block": "Venta", "default_visible": True, "type": "text"},
    {"key": "peaks_count", "label": "Picos sin clasificar", "block": "Venta", "default_visible": False, "type": "number", "align": "right"},
    # Bloque Inventario
    {"key": "available_today", "label": "Disponible hoy", "block": "Inventario", "default_visible": True, "type": "number", "align": "right"},
    {"key": "incoming_qty", "label": "Por llegar para inventario", "block": "Inventario", "default_visible": True, "type": "number", "align": "right"},
    {"key": "total_to_sell", "label": "Total para vender", "block": "Inventario", "default_visible": True, "type": "number", "align": "right"},
    {"key": "coverage_months", "label": "Cobertura (meses)", "block": "Inventario", "default_visible": True, "type": "number", "align": "right"},
    {"key": "cedis_qty", "label": "Existencia en CEDIS", "block": "Inventario", "default_visible": False, "type": "number", "align": "right"},
    {"key": "stores_qty", "label": "Existencia en tiendas", "block": "Inventario", "default_visible": False, "type": "number", "align": "right"},
    {"key": "reserved_qty", "label": "Apartado", "block": "Inventario", "default_visible": False, "type": "number", "align": "right"},
    {"key": "rezagados_qty", "label": "En rezagados", "block": "Inventario", "default_visible": False, "type": "number", "align": "right"},
    {"key": "reparaciones_qty", "label": "En reparaciones", "block": "Inventario", "default_visible": False, "type": "number", "align": "right"},
    {"key": "outlet_qty", "label": "En outlet", "block": "Inventario", "default_visible": False, "type": "number", "align": "right"},
    {"key": "overdue_90_qty", "label": "OC vencida > 90 días", "block": "Inventario", "default_visible": False, "type": "number", "align": "right"},
    {"key": "next_arrival_date", "label": "Próxima llegada", "block": "Inventario", "default_visible": False, "type": "text"},
    {"key": "promo_at_arrival", "label": "Promoción en fecha de llegada", "block": "Inventario", "default_visible": False, "type": "text"},
    # Bloque Resurtido
    {"key": "suggested_order_qty", "label": "Sugerido", "block": "Resurtido", "default_visible": True, "type": "number", "align": "right"},
    {"key": "order_qty", "label": "Cantidad a pedir", "block": "Resurtido", "default_visible": True, "type": "number", "align": "right", "security_field": "manual_order_qty"},
    {"key": "why_replenish", "label": "Por qué (resurtido)", "block": "Resurtido", "default_visible": True, "type": "text"},
    {"key": "target_level", "label": "Nivel objetivo", "block": "Resurtido", "default_visible": False, "type": "number", "align": "right"},
    {"key": "order_cost", "label": "Costo del pedido (sin IVA)", "block": "Resurtido", "default_visible": False, "type": "currency", "align": "right", "hide_for_store": True},
    {"key": "order_cbm", "label": "CBM del pedido", "block": "Resurtido", "default_visible": False, "type": "number", "align": "right"},
    {"key": "min_order_qty", "label": "Mínimo de compra", "block": "Resurtido", "default_visible": False, "type": "number", "align": "right", "security_field": "min_order_qty"},
    {"key": "order_multiple", "label": "Múltiplo de compra", "block": "Resurtido", "default_visible": False, "type": "number", "align": "right", "security_field": "order_multiple"},
    {"key": "out_of_budget", "label": "Fuera de presupuesto", "block": "Resurtido", "default_visible": False, "type": "bool"},
    # Bloque Precio
    {"key": "current_discount_pct", "label": "Descuento vigente", "block": "Precio", "default_visible": True, "type": "percent", "align": "right"},
    {"key": "margin_pct", "label": "Margen", "block": "Precio", "default_visible": True, "type": "percent", "align": "right", "hide_for_store": True},
    {"key": "real_margin_after_discount_pct", "label": "Margen real tras descuento", "block": "Precio", "default_visible": False, "type": "percent", "align": "right", "hide_for_store": True},
    {"key": "real_margin_landed_pct", "label": "Margen real puesto en CEDIS", "block": "Precio", "default_visible": False, "type": "percent", "align": "right", "hide_for_store": True},
    {"key": "next_discount_pct", "label": "Nuevo descuento", "block": "Precio", "default_visible": True, "type": "percent", "align": "right", "security_field": "manual_discount_pct"},
    {"key": "supplier_cost", "label": "Costo proveedor (sin IVA)", "block": "Precio", "default_visible": False, "type": "currency", "align": "right", "security_field": "cost", "hide_for_store": True},
    {"key": "landed_cost", "label": "Costo puesto (sin IVA)", "block": "Precio", "default_visible": False, "type": "currency", "align": "right", "hide_for_store": True},
    {"key": "list_price", "label": "Precio de lista (sin IVA)", "block": "Precio", "default_visible": False, "type": "currency", "align": "right", "security_field": "list_price"},
    {"key": "net_price", "label": "Precio neto (sin IVA)", "block": "Precio", "default_visible": False, "type": "currency", "align": "right"},
    {"key": "markup", "label": "Markup", "block": "Precio", "default_visible": False, "type": "number", "align": "right", "hide_for_store": True},
    {"key": "suggested_discount_pct", "label": "Sugerido de descuento", "block": "Precio", "default_visible": False, "type": "percent", "align": "right"},
    {"key": "dynamic_discount_pct", "label": "Sugerido dinámico", "block": "Precio", "default_visible": False, "type": "percent", "align": "right"},
    {"key": "price_sensitivity", "label": "Sensibilidad al precio", "block": "Precio", "default_visible": False, "type": "text"},
    {"key": "why_discount", "label": "Por qué (descuento)", "block": "Precio", "default_visible": False, "type": "text"},
]


def _overlay_live_photos(row: Dict[str, Any]) -> None:
    """Superpone URLs vivas del índice GitHub + Cotizacipón RAM (solo lectura)."""
    idx = get_photo_index()
    info = idx.get_photos_for_product(
        row.get("sku", ""),
        photo_key=row.get("photo_key"),
        supplier_sku=row.get("supplier_sku"),
        product_name=row.get("name", ""),
        supplier_name=row.get("supplier_name") or "",
        auto_sync=False,
    )
    if info:
        if info.get("product_photo_url"):
            row["photo_product_url"] = info["product_photo_url"]
        if info.get("finish_photo_url"):
            row["photo_finish_url"] = info["finish_photo_url"]
        if info.get("gallery"):
            row["photo_gallery"] = info["gallery"]


# Campos pesados exclusivos de la Ficha de producto (se omiten en la tabla /api/panel)
PANEL_DETAIL_ONLY_KEYS = frozenset(
    {
        "chart_24m",
        "how_calculated",
        "inventory_by_location",
        "open_orders",
        "commercial_analysis",
        "per_store_sales",
        "exhibition_status_by_store_id",
        "photo_gallery",
        "trial_evaluation",
        "substitute_comparison",
        "exhibition_lines",
        "sell_through",
        "historical_list_prices",
        "floor_display_events",
        "eligible_display_stores",
    }
)


def _enrich_row_for_ui(
    row: Dict[str, Any],
    sku_by_id: Dict[int, str],
    *,
    overlay_photos: bool = False,
    slim_for_table: bool = False,
) -> Dict[str, Any]:
    """Asegura compatibilidad total con los alias de columnas de `panel_maestro.js`."""
    if slim_for_table:
        r = {k: v for k, v in row.items() if k not in PANEL_DETAIL_ONLY_KEYS}
    else:
        r = dict(row)
    if overlay_photos:
        _overlay_live_photos(r)

    r["top_subcategory"] = r.get("top_subcategory_name", "")
    r["payment_terms"] = r.get("supplier_payment_terms", "")
    r["measures"] = r.get("dimensions", "")
    r["units_per_exhibited_month"] = r.get("pieces_per_month_exhibited_6m")
    r["avg_sale_discount_pct"] = r.get("avg_discount_6m")
    r["sales_base_discount_units"] = r.get("units_6m_base_discount")
    r["sales_aggressive_discount_units"] = r.get("units_6m_aggressive_discount")
    r["peaks_count"] = r.get("unclassified_peaks_count", 0)
    r["cedis_qty"] = r.get("cedis_available", 0)
    r["stores_qty"] = r.get("store_physical_total", 0)
    r["reserved_qty"] = r.get("reserved_total", 0)
    r["promo_at_arrival"] = r.get("promo_cycle_at_arrival")
    r["dynamic_discount_pct"] = r.get("dynamic_suggested_discount_pct")
    rep_id = r.get("replaces_product_id")
    r["replaces_product_sku"] = sku_by_id.get(rep_id) if rep_id else None

    overrides: Dict[str, Any] = {}
    if r.get("order_qty_edited"):
        overrides["order_qty"] = {
            "suggested": r.get("suggested_order_qty"),
            "current": r.get("order_qty"),
            "edited": True,
            "user": r.get("manual_order_qty_by"),
            "at": r.get("manual_order_qty_at"),
        }
    if r.get("discount_edited"):
        overrides["next_discount_pct"] = {
            "suggested": r.get("suggested_discount_pct"),
            "current": r.get("next_discount_pct"),
            "edited": True,
            "user": r.get("manual_discount_by"),
            "at": r.get("manual_discount_at"),
        }
    r["overrides"] = overrides
    return r


AUDIT_FIELD_UI_ALIASES: Dict[str, str] = {
    "manual_order_qty": "order_qty",
    "manual_discount_pct": "next_discount_pct",
    "cost": "supplier_cost",
    "allowed_formats_json": "format",
    "allowed_cities_json": "city",
    "dimensions": "measures",
    "set_number": "set_code",
}


def _attach_last_audit_map(conn, rows: List[Dict[str, Any]]) -> None:
    """Adjunta `last_audit` (último cambio por campo en 1 sola consulta) para tooltip de bitácora."""
    if not rows:
        return
    pids = sorted({int(r["id"]) for r in rows if r.get("id") is not None})
    if not pids:
        return
    ph = ",".join("?" for _ in pids)
    audit_rows = conn.execute(
        f"""
        SELECT product_id, field_name, username, on_behalf_of, old_value, new_value, reason, created_at
        FROM audit_log
        WHERE product_id IN ({ph})
        ORDER BY id DESC
        """,
        pids,
    ).fetchall()
    by_pid: Dict[int, Dict[str, Dict[str, Any]]] = {}
    for ar in audit_rows:
        pid = int(ar["product_id"])
        fname = ar["field_name"]
        pmap = by_pid.setdefault(pid, {})
        entry = {
            "field": fname,
            "username": ar["username"],
            "on_behalf_of": ar["on_behalf_of"],
            "old_value": ar["old_value"],
            "new_value": ar["new_value"],
            "reason": ar["reason"],
            "created_at": ar["created_at"],
        }
        if fname not in pmap:
            pmap[fname] = entry
        alias = AUDIT_FIELD_UI_ALIASES.get(fname)
        if alias and alias not in pmap:
            pmap[alias] = entry
    for r in rows:
        r["last_audit"] = by_pid.get(int(r["id"]), {})


def _load_creata_category_meta_map(
    conn: sqlite3.Connection,
    product_ids: Optional[List[int]] = None,
) -> Dict[int, Dict[str, Any]]:
    """Carga los metadatos DOC 4 de categoría desde `products` en una sola consulta."""
    cols = (
        "id, creata_category, proposed_category, proposed_category_reason, "
        "proposed_category_status, category_pinned, category_review_date, "
        "base_product_id, category_last_changed_at"
    )
    if product_ids is not None:
        pids = sorted({int(pid) for pid in product_ids if pid is not None})
        if not pids:
            return {}
        ph = ",".join("?" for _ in pids)
        rows = conn.execute(f"SELECT {cols} FROM products WHERE id IN ({ph})", pids).fetchall()
    else:
        rows = conn.execute(f"SELECT {cols} FROM products WHERE archived = 0").fetchall()
    return {int(r["id"]): dict(r) for r in rows}


def _attach_creata_category_fields(
    conn: sqlite3.Connection,
    rows: List[Dict[str, Any]],
    *,
    meta_by_id: Optional[Dict[int, Dict[str, Any]]] = None,
) -> None:
    """Adjunta campos DOC 4 de categoría a cada fila del panel sin alterar columnas/alias legados."""
    if not rows:
        return
    if meta_by_id is None:
        pids = [int(r["id"]) for r in rows if r.get("id") is not None]
        meta_by_id = _load_creata_category_meta_map(conn, pids)
    for r in rows:
        pid = r.get("id")
        meta = meta_by_id.get(int(pid), {}) if pid is not None else {}
        merged = {**r, **meta} if meta else r
        ccat = resolve_product_category(merged)
        r["creata_category"] = ccat
        r["creata_category_label"] = CREATA_CATEGORY_LABELS.get(ccat, ccat)
        r["proposed_category"] = meta.get("proposed_category", r.get("proposed_category"))
        r["proposed_category_reason"] = meta.get("proposed_category_reason", r.get("proposed_category_reason") or "")
        r["proposed_category_status"] = meta.get("proposed_category_status", r.get("proposed_category_status") or "")
        r["category_pinned"] = bool(meta.get("category_pinned", r.get("category_pinned") or 0))
        r["category_review_date"] = meta.get("category_review_date", r.get("category_review_date"))
        r["base_product_id"] = meta.get("base_product_id", r.get("base_product_id"))
        r["category_last_changed_at"] = meta.get("category_last_changed_at", r.get("category_last_changed_at"))


def _build_columns_for_user(conn, user: Dict[str, Any]) -> List[Dict[str, Any]]:
    hide_fin = _user_hides_financials(conn, user)
    stamp = get_db_state_stamp(conn)
    ckey = (stamp[0], stamp[1], stamp[2], user["id"], user["role"], hide_fin)
    with _CACHE_LOCK:
        cached = _COLUMNS_CACHE.get(ckey)
        if cached is not None:
            return cached

    cols_out: List[Dict[str, Any]] = []
    for c in PANEL_COLUMNS_CATALOG:
        if hide_fin and c.get("hide_for_store"):
            continue
        item = {
            "key": c["key"],
            "label": c["label"],
            "block": c["block"],
            "default_visible": c["default_visible"],
            "type": c["type"],
            "align": c.get("align", "left"),
            "editable": False,
            "protected": False,
            "can_edit": False,
        }
        sec_field = c.get("security_field")
        if sec_field:
            access = get_field_access_for_user(conn, user, sec_field)
            item["editable"] = bool(access["editable"] and not access["requires_password"])
            item["protected"] = bool(access["level"] == "protegida")
            item["can_edit"] = bool(access["editable"])
        cols_out.append(item)

    with _CACHE_LOCK:
        _COLUMNS_CACHE[ckey] = cols_out
    return cols_out


def _compute_top_bar(rows: List[Dict[str, Any]], budgets_by_cat: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    budget_total = round(sum(max(0.0, float(b.get("gross_cap") or 0.0)) for b in budgets_by_cat.values()), 2)
    budget_used = round(sum(float(b.get("used_cost") or 0.0) for b in budgets_by_cat.values()), 2)
    budget_available = round(sum(float(b.get("available") or 0.0) for b in budgets_by_cat.values()), 2)
    total_order_cost = round(sum(float(r.get("order_cost") or 0.0) for r in rows), 2)
    total_order_units = int(round(sum(float(r.get("order_qty") or 0.0) for r in rows)))
    total_cbm = round(sum(float(r.get("order_cbm") or 0.0) for r in rows), 2)
    oob_rows = [r for r in rows if r.get("out_of_budget")]
    oob_cost = round(sum(float(r.get("order_cost") or 0.0) for r in oob_rows), 2)

    sem_counts = {"rojo": 0, "ámbar": 0, "verde": 0, "gris": 0}
    for r in rows:
        col = (r.get("semaphore") or {}).get("color", "gris")
        sem_counts[col] = sem_counts.get(col, 0) + 1

    budget_pct = round((budget_used / budget_total * 100.0), 1) if budget_total > 0 else 0.0
    return {
        "budget_total": budget_total,
        "budget_used": budget_used,
        "budget_remaining": round(budget_available - total_order_cost, 2),
        "budget_pct": budget_pct,
        "total_order_cost": total_order_cost,
        "total_order_units": total_order_units,
        "total_cbm": total_cbm,
        "out_of_budget_top_cost": oob_cost,
        "out_of_budget_top_count": len(oob_rows),
        "red_count": sem_counts["rojo"],
        "amber_count": sem_counts["ámbar"],
        "green_count": sem_counts["verde"],
        "gray_count": sem_counts["gris"],
    }


def _filter_panel_rows(
    rows: List[Dict[str, Any]],
    args: Dict[str, Any],
    user: Dict[str, Any],
    *,
    cat_meta_by_id: Optional[Dict[int, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    tab = (args.get("tab") or "panel_maestro").strip().lower()
    search = (args.get("search") or "").strip().lower()
    only_red = str(args.get("only_red") or "").strip().lower() in ("1", "true", "si")
    status_f = (args.get("status") or "").strip()
    raw_creata_cat_f = (args.get("creata_category") or "").strip()
    creata_cat_f = normalize_creata_category(raw_creata_cat_f) if raw_creata_cat_f else ""
    if raw_creata_cat_f and not creata_cat_f:
        creata_cat_f = raw_creata_cat_f.upper()
    cat_f = (args.get("category") or "").strip()
    subcat_f = (args.get("subcategory") or "").strip()
    sup_f = (args.get("supplier") or "").strip()
    fmt_f = (args.get("format") or "").strip()
    city_f = (args.get("city") or "").strip()
    sem_f = (args.get("semaphore") or "").strip().lower()
    is_top_f = (args.get("is_top") or "").strip().lower()
    alert_f = (args.get("alert") or "").strip().lower()
    store_f = (args.get("store_id") or "").strip()
    sens_f = (args.get("price_sensitivity") or "").strip().lower()
    rot_f = (args.get("rotation_label") or "").strip().lower()
    perf_f = (args.get("performance_label") or "").strip().lower()
    subst_f = (args.get("has_substitute") or "").strip().lower()
    edited_f = (args.get("edited_only") or "").strip().lower()
    set_f = (args.get("is_set") or "").strip().lower()
    unexh_only_arg = str(args.get("unexhibited_only") or "").strip().lower() in ("1", "true", "si", "sí")
    unexh_color_f = (args.get("unexhibited_color") or "").strip().lower()

    extra_filters: Dict[str, Any] = {}
    raw_filters = args.get("filters")
    if raw_filters:
        try:
            extra_filters = json.loads(raw_filters) if isinstance(raw_filters, str) else dict(raw_filters)
        except Exception:
            extra_filters = {}

    if not unexh_only_arg and extra_filters.get("unexhibited_only") in (True, 1, "1", "true", "si", "sí"):
        unexh_only_arg = True
    if not unexh_color_f and extra_filters.get("unexhibited_color"):
        unexh_color_f = str(extra_filters.get("unexhibited_color")).strip().lower()
    norm_ucol = (
        {"red": "rojo", "amber": "ámbar", "ambar": "ámbar", "green": "verde", "gray": "gris", "grey": "gris"}.get(
            unexh_color_f, unexh_color_f
        )
        if unexh_color_f
        else ""
    )

    out: List[Dict[str, Any]] = []
    for r in rows:
        st = r.get("status") or ""
        meta = cat_meta_by_id.get(int(r["id"]), {}) if (cat_meta_by_id and r.get("id") is not None) else {}
        ccat = resolve_product_category({**r, **meta} if meta else r)
        if tab == "candidatos":
            if st not in ("Candidato", "Prueba", "Sin definir") and ccat != "NEW":
                continue
        elif tab == "rezagados":
            if st not in ("Rezagado", "Outlet") and ccat != "DESCON":
                continue
        elif tab == "bajas":
            if st != "Baja" and ccat != "ARCHIVADO":
                continue
        else:
            # Panel maestro principal: todos excepto Baja/ARCHIVADO (salvo que filtren explícitamente)
            if not status_f and not creata_cat_f and (st == "Baja" or ccat == "ARCHIVADO"):
                continue

        # Excluir categoría Telas por defecto del Panel maestro (las telas viven dentro de cada producto;
        # siguen accesibles solo si el usuario filtra explícitamente category=Telas)
        if not cat_f and not creata_cat_f and _is_fabric_category(r.get("category")):
            continue

        if only_red and (r.get("semaphore") or {}).get("color") != "rojo":
            continue
        if sem_f:
            norm_sem = {"red": "rojo", "amber": "ámbar", "ambar": "ámbar", "green": "verde", "gray": "gris"}.get(sem_f, sem_f)
            if (r.get("semaphore") or {}).get("color") != norm_sem:
                continue
        if status_f and st.lower() != status_f.lower():
            continue
        if creata_cat_f and ccat != creata_cat_f:
            continue
        if cat_f and (r.get("category") or "").lower() != cat_f.lower():
            continue
        if subcat_f and (r.get("subcategory") or "").lower() != subcat_f.lower():
            continue
        if sup_f and sup_f.lower() not in (r.get("supplier_name") or "").lower():
            continue
        if fmt_f and fmt_f.lower() not in (r.get("format") or "").lower():
            continue
        if city_f and city_f.lower() not in (r.get("city") or "").lower():
            continue
        if is_top_f in ("1", "true", "si") and not r.get("is_top"):
            continue
        if is_top_f in ("0", "false", "no") and r.get("is_top"):
            continue
        if alert_f:
            names = [str(a).lower() for a in (r.get("alert_names") or [])]
            if not any(alert_f in n for n in names):
                continue
        if sens_f and (r.get("price_sensitivity") or "").strip().lower() != sens_f:
            continue
        if rot_f and (r.get("rotation_label") or "").strip().lower() != rot_f:
            continue
        if perf_f and (r.get("performance_label") or "").strip().lower() != perf_f:
            continue
        if subst_f in ("1", "true", "si") and not r.get("replaces_product_id"):
            continue
        if subst_f in ("0", "false", "no") and r.get("replaces_product_id"):
            continue
        if edited_f in ("1", "true", "si") and not (r.get("order_qty_edited") or r.get("discount_edited")):
            continue
        if set_f in ("1", "true", "si") and not (r.get("is_set") or r.get("set_code")):
            continue
        if set_f in ("0", "false", "no") and (r.get("is_set") or r.get("set_code")):
            continue
        is_unexh = (
            bool(r.get("unexhibited_applies"))
            if "unexhibited_applies" in r
            else (r.get("days_without_display") is not None and int(r.get("unexhibited_qty") or 0) > 0)
        )
        if unexh_only_arg and not is_unexh:
            continue
        if norm_ucol:
            row_ucol = str(
                r.get("unexhibited_color") or (r.get("unexhibited_semaphore") or {}).get("color") or ""
            ).strip().lower()
            row_ucol_norm = {"ambar": "ámbar", "amber": "ámbar", "red": "rojo", "green": "verde", "gray": "gris"}.get(
                row_ucol, row_ucol
            )
            if not is_unexh or row_ucol_norm != norm_ucol:
                continue
        if store_f and store_f.isdigit():
            sid = int(store_f)
            if user["role"] == "gerente_tienda" and user.get("store_id") and sid != int(user["store_id"]):
                continue
            st_map = r.get("exhibition_status_by_store_id") or {
                v.get("store_id"): v for v in (r.get("exhibition_status_by_store") or {}).values() if isinstance(v, dict)
            }
            st_entry = st_map.get(sid) or st_map.get(str(sid))
            if not st_entry or (not st_entry.get("allowed") and st_entry.get("state") != "En piso"):
                continue

        if search:
            hay = " ".join(
                str(r.get(k) or "")
                for k in ("sku", "name", "model", "category", "subcategory", "supplier_name", "status", "set_code")
            ).lower()
            if search not in hay:
                continue

        if extra_filters:
            matched = True
            for col_k, needle in extra_filters.items():
                if col_k in ("unexhibited_only", "unexhibited_color"):
                    continue
                if needle is None or str(needle).strip() == "":
                    continue
                val = r.get(col_k)
                if str(needle).strip().lower() not in str(val or "").lower():
                    matched = False
                    break
            if not matched:
                continue

        out.append(r)

    # Orden: Top en rojo primero por defecto (PM Sec. 8).
    # Cuando se ordena por columna (`sort_by`), los valores `None` SIEMPRE van al final (tanto asc como desc).
    sort_by = (args.get("sort_by") or "").strip()
    sort_dir = (args.get("sort_dir") or "asc").strip().lower()
    if sort_by:
        rev = sort_dir == "desc"

        def _extract_sort_val(item: Dict[str, Any]):
            val = item.get(sort_by)
            if isinstance(val, dict):
                val = val.get("label") or val.get("color")
            return val

        def _sort_key_non_null(item: Dict[str, Any]):
            val = _extract_sort_val(item)
            if isinstance(val, (int, float)):
                return (0, float(val), "")
            return (1, 0.0, str(val).lower())

        non_null = [r for r in out if _extract_sort_val(r) is not None]
        nulls = [r for r in out if _extract_sort_val(r) is None]
        non_null.sort(key=_sort_key_non_null, reverse=rev)
        out = non_null + nulls
    else:
        sem_rank = {"rojo": 0, "ámbar": 1, "gris": 2, "verde": 3}
        out.sort(
            key=lambda x: (
                0 if (x.get("is_top") and (x.get("semaphore") or {}).get("color") == "rojo") else 1,
                sem_rank.get((x.get("semaphore") or {}).get("color", "gris"), 9),
                0 if x.get("is_top") else 1,
                str(x.get("name") or "").lower(),
            )
        )
    return out


def _build_groups(rows: List[Dict[str, Any]], group_by: str) -> List[Dict[str, Any]]:
    if not group_by:
        return []
    key_map = {
        "supplier": "supplier_name",
        "category": "category",
        "model": "model",
        "set": "set_code",
    }
    field = key_map.get(group_by, group_by)
    buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in rows:
        gval = str(r.get(field) or "Sin asignar")
        buckets[gval].append(r)

    groups: List[Dict[str, Any]] = []
    for gkey, items in sorted(buckets.items(), key=lambda kv: kv[0].lower()):
        groups.append(
            {
                "key": gkey,
                "label": gkey,
                "count": len(items),
                "row_ids": [i["id"] for i in items],
                "subtotals": {
                    "available_today": round(sum(float(i.get("available_today") or 0) for i in items), 1),
                    "incoming_qty": round(sum(float(i.get("incoming_qty") or 0) for i in items), 1),
                    "total_to_sell": round(sum(float(i.get("total_to_sell") or 0) for i in items), 1),
                    "order_qty": int(round(sum(float(i.get("order_qty") or 0) for i in items))),
                    "order_cbm": round(sum(float(i.get("order_cbm") or 0) for i in items), 2),
                    "order_cost": round(sum(float(i.get("order_cost") or 0) for i in items), 2),
                },
            }
        )
    return groups


# ---------------------------------------------------------------------------
# 1. Inicio ("¿qué tengo que hacer hoy?")
# ---------------------------------------------------------------------------

@panel_bp.route("/api/inicio", methods=["GET"])
@panel_bp.route("/api/home", methods=["GET"])
@auth_required("inicio")
def get_inicio():
    conn = get_db()
    user = g.current_user
    role = user["role"]

    def _build():
        pipe = get_cached_pipeline(conn)
        rows = pipe["panel_rows"]
        panel_by_id = pipe["panel_by_product"]
        kpis = dict(pipe["summary_kpis"])
        params_map = load_parameters_map(conn)
        unexh_amber_days = int(get_param(params_map, "unexhibited_amber_days", default=30) or 30)
        unexh_red_days = int(get_param(params_map, "unexhibited_red_days", default=60) or 60)
        kpis["unexhibited_amber_days"] = unexh_amber_days
        kpis["unexhibited_red_days"] = unexh_red_days
        kpis["unexhibited_60d_count"] = int(kpis.get("unexhibited_60d_count") or 0)
        kpis["unexhibited_60d_cost_mxn"] = round(float(kpis.get("unexhibited_60d_cost_mxn") or 0.0), 2)
        raw_overdue = pipe["overdue_orders"] or []
        overdue_orders = []
        overdue_cost_total = 0.0
        for o in raw_overdue:
            pid = o.get("product_id")
            prow = panel_by_id.get(pid, {})
            qty_p = float(o.get("qty_pending") if o.get("qty_pending") is not None else (o.get("qty") or 0.0))
            unit_landed = float(prow.get("landed_cost") or o.get("unit_cost") or 0.0)
            line_cost = round(float(o.get("overdue_cost_landed")) if o.get("overdue_cost_landed") is not None else qty_p * unit_landed, 2)
            overdue_cost_total += line_cost
            po_id = o.get("po_id") if o.get("po_id") is not None else o.get("id")
            overdue_orders.append(
                {
                    **o,
                    "id": po_id,
                    "po_id": po_id,
                    "qty": qty_p,
                    "qty_pending": qty_p,
                    "overdue_cost_landed": line_cost,
                }
            )
        kpis["overdue_orders_cost"] = round(overdue_cost_total, 2)
        budgets = pipe["budgets"]["categories"]
        exh = pipe["exhibition"]
        disc = pipe["discounts"]

        # Métricas complementarias para los 4 indicadores de salud de Inicio
        total_top = sum(1 for r in rows if r["is_top"])
        top_avail = sum(1 for r in rows if r["is_top"] and float(r.get("available_today") or 0) > 0)
        kpis["top_availability_pct"] = round((top_avail / total_top * 100.0), 1) if total_top else 100.0
        total_monthly_cogs = sum(
            float(r.get("avg_monthly_sales") or 0) * float(r.get("landed_cost") or 0) for r in rows
        )
        kpis["inventory_days"] = (
            int(round((kpis["total_inventory_cost"] / (total_monthly_cogs / 30.0))))
            if total_monthly_cogs > 0
            else 0
        )

        # Conteos para las 10 tarjetas por rol (Manual Sec. 3 y PM Sec. 7.1)
        top_stockout = sum(1 for r in rows if r["is_top"] and (r["available_today"] <= 0 or (r["semaphore"]["color"] == "rojo")))
        over_90 = sum(1 for o in overdue_orders if o["over_90_days"])
        pending_proposals = int(
            conn.execute("SELECT COUNT(*) FROM order_proposals WHERE status = 'enviado'").fetchone()[0]
        )
        oob_top_count = sum(1 for r in rows if r.get("out_of_budget"))
        overstock_count = sum(1 for r in rows if (r.get("indicators") or {}).get("exceso", {}).get("color") == "rojo")
        trial_due = sum(
            1 for r in rows if r["status"] == "Prueba" and (r.get("trial_evaluation") or {}).get("ready_for_decision")
        )
        rezagado_cand = sum(1 for r in rows if r.get("days_on_floor_no_sale", 0) >= 100 and r["status"] not in ("Rezagado", "Outlet", "Baja"))
        rezagados_clock = len(disc.get("rezagado_clock") or [])
        dynamic_adj = len(disc.get("dynamic_adjustments") or [])
        unclassified_peaks = int(kpis.get("unclassified_peaks_count") or 0)
        pending_exchanges = int(
            conn.execute("SELECT COUNT(*) FROM exchange_requests WHERE status = 'enviada'").fetchone()[0]
        )
        uncertified_prods = sum(1 for r in rows if not r.get("certified"))
        red_budgets = sum(1 for b in budgets.values() if (b.get("semaphore") or {}).get("color") == "rojo")
        upcoming_15d = len(pipe.get("upcoming_arrivals_15d") or [])

        def _card(cid, title, count, sev, detail, target_view, filter_params):
            sev_labels = {"rojo": "Requiere acción hoy", "ámbar": "Atender esta semana", "verde": "Al día", "gris": "Sin certificar"}
            return {
                "id": cid,
                "title": title,
                "count": count,
                "severity": sev if count > 0 else "verde",
                "severity_label": sev_labels.get(sev if count > 0 else "verde", "Al día"),
                "detail": detail,
                "target_view": target_view,
                "filter_params": filter_params,
            }

        all_cards = [
            _card("top_quiebre", "Top en riesgo de quiebre", top_stockout, "rojo", "Productos Top sin existencia o con cobertura crítica", "panel_maestro", {"is_top": 1, "only_red": 1}),
            _card("ordenes_vencidas", "Órdenes vencidas más de 90 días", over_90, "rojo", "Excluidas de Por llegar; cancelar o exigir fecha", "panel_maestro", {"only_red": 1, "alert": "vencida"}),
            _card("pedidos_aprobar", "Pedidos por aprobar", pending_proposals, "rojo" if pending_proposals else "verde", "Propuestas enviadas por Compras pendientes de Dirección", "presupuesto", {"tab": "aprobacion"}),
            _card("fuera_presupuesto", "Top fuera de presupuesto", oob_top_count, "rojo", "Excepciones Top que exceden el tope de su categoría", "presupuesto", {"tab": "resumen"}),
            _card("categorias_excedidas", "Categorías con presupuesto excedido", red_budgets, "rojo", "Revisar lista de liberación para liberar capital", "presupuesto", {"tab": "liberacion"}),
            _card("picos_clasificar", "Picos de venta por clasificar", unclassified_peaks, "ámbar", "Clasificar como Proyecto, Promoción, Tendencia o Atípico", "analisis", {"report": "picos_proyectos"}),
            _card("ajustes_dinamicos", "Ajustes dinámicos sugeridos", dynamic_adj, "ámbar", "Productos con desviación semanal en la promoción en curso", "promociones", {"tab": "ajustes"}),
            _card("reloj_rezagados", "Rezagados y candidatos (>100 días)", rezagado_cand + rezagados_clock, "ámbar", "Reloj de rezagados y piso sin venta", "promociones", {"tab": "rezagados"}),
            _card("intercambios_pendientes", "Solicitudes de intercambio", pending_exchanges, "ámbar", "Intercambios de exhibición enviados por tiendas", "tiendas", {"tab": "intercambios"}),
            _card("pruebas_evaluar", "Productos en prueba por evaluar", trial_due, "ámbar", "Cumplieron 60 días de prueba en piso", "panel_maestro", {"tab": "candidatos", "status": "Prueba"}),
            _card("sobrestock", "Exceso de inventario (>240 días)", overstock_count, "ámbar", "Productos con sobrestock severo o sin venta en 12 meses", "panel_maestro", {"only_red": 1}),
            _card("llegadas_15d", "Llegadas próximas (15 días)", upcoming_15d, "verde", "Mercancía programada para arribo en las próximas 2 semanas", "promociones", {"tab": "calendario"}),
            _card("sin_exhibir_60d", f"Sin exhibirse ({unexh_red_days} días o más)", kpis["unexhibited_60d_count"], "rojo", "Productos con existencia en almacén sin exhibirse en piso", "panel_maestro", {"unexhibited_only": 1, "sort_by": "days_without_display", "sort_dir": "desc"}),
            _card("sin_certificar", "Datos pendientes / Sin certificar", uncertified_prods, "gris", "Productos con CBM, costo o días de producción sin certificar", "configuracion", {"tab": "pendientes"}),
        ]

        role_card_ids = {
            "direccion": ["pedidos_aprobar", "fuera_presupuesto", "categorias_excedidas", "top_quiebre", "sin_exhibir_60d", "ordenes_vencidas", "sobrestock", "pruebas_evaluar", "picos_clasificar", "sin_certificar", "llegadas_15d"],
            "compras": ["top_quiebre", "ordenes_vencidas", "fuera_presupuesto", "categorias_excedidas", "llegadas_15d", "sin_exhibir_60d", "sin_certificar", "sobrestock", "pedidos_aprobar", "pruebas_evaluar", "picos_clasificar"],
            "gerente_comercial": ["top_quiebre", "sin_exhibir_60d", "picos_clasificar", "ajustes_dinamicos", "reloj_rezagados", "intercambios_pendientes", "pruebas_evaluar", "sobrestock", "categorias_excedidas", "sin_certificar", "llegadas_15d"],
            "almacen": ["llegadas_15d", "sin_exhibir_60d", "ordenes_vencidas", "intercambios_pendientes", "top_quiebre", "sobrestock", "sin_certificar"],
            "administrador": ["sin_certificar", "sin_exhibir_60d", "ordenes_vencidas", "pedidos_aprobar", "picos_clasificar", "top_quiebre"],
        }

        store_home = None
        if role == "gerente_tienda":
            sid = user.get("store_id")
            store_obj = next((s for s in exh.get("stores", []) if s["id"] == sid), None)
            sug_in = exh.get("suggested_in_by_store", {}).get(sid, [])
            sug_out = exh.get("suggested_out_by_store", {}).get(sid, [])
            top_miss = exh.get("top_missing_by_store", {}).get(sid, [])
            on_floor_rows = []
            without_backup = []
            for r in rows:
                st_entry = (r.get("exhibition_status_by_store_id") or {}).get(sid)
                if st_entry and st_entry.get("state") == "En piso":
                    on_floor_rows.append(r)
                    backup = float(r.get("cedis_available") or 0) + float(st_entry.get("warehouse_qty") or 0)
                    if backup <= 0:
                        without_backup.append({"id": r["id"], "sku": r["sku"], "name": r["name"], "detail": "Sin respaldo en bodega ni CEDIS"})
            recent_disc = conn.execute(
                """
                SELECT dbl.product_id, p.sku, p.name, dbl.new_discount_pct, db.start_date
                FROM discount_batch_lines dbl
                JOIN discount_batches db ON db.id = dbl.batch_id
                JOIN products p ON p.id = dbl.product_id
                WHERE db.status IN ('programado', 'vigente')
                ORDER BY db.id DESC LIMIT 8
                """
            ).fetchall()
            store_unexh_60d_count = sum(
                1
                for r in rows
                if r.get("days_without_display") is not None
                and int(r.get("days_without_display") or 0) >= unexh_red_days
                and ((r.get("exhibition_status_by_store_id") or {}).get(sid) or {}).get("allowed")
            )
            kpis["unexhibited_60d_count"] = store_unexh_60d_count
            kpis.pop("unexhibited_60d_cost_mxn", None)
            store_home = {
                "store_id": sid,
                "store_name": store_obj["name"] if store_obj else user.get("store_name"),
                "on_floor_count": len(on_floor_rows),
                "unexhibited_60d_count": store_unexh_60d_count,
                "entering_this_week": sug_in[:6],
                "leaving_this_week": sug_out[:6],
                "without_backup": without_backup[:8],
                "recent_price_changes": [
                    {"id": x["product_id"], "sku": x["sku"], "name": x["name"], "new_discount_pct": x["new_discount_pct"], "detail": f"Vigencia desde {x['start_date']}"}
                    for x in recent_disc
                ],
            }
            cards = [
                _card("top_faltantes_tienda", "Top que faltan en piso", len(top_miss), "rojo", "Productos Top permitidos para tu tienda sin exhibición", "tiendas", {"tab": "sugeridos"}),
                _card("sin_respaldo_tienda", "En piso sin respaldo en bodega/CEDIS", len(without_backup), "rojo", "Evita vender la última pieza sin aviso", "tiendas", {"tab": "mi_piso"}),
                _card("sugeridos_intercambio", "Sugeridos Sale / Entra esta semana", len(sug_in) + len(sug_out), "ámbar", "Propuestas para renovar tu piso", "tiendas", {"tab": "sugeridos"}),
                _card("intercambios_tienda", "Solicitudes de intercambio", pending_exchanges, "ámbar", "Seguimiento de traslados de exhibición", "tiendas", {"tab": "intercambios"}),
            ]
        else:
            wanted = role_card_ids.get(role, [c["id"] for c in all_cards[:10]])
            by_id = {c["id"]: c for c in all_cards}
            cards = [by_id[cid] for cid in wanted if cid in by_id]

        out_inicio = {
            "role": role,
            "as_of_date": pipe["as_of"],
            "kpis": kpis,
            "unexhibited_60d_count": kpis["unexhibited_60d_count"],
            "unexhibited_red_days": unexh_red_days,
            "overdue_orders": [] if role == "gerente_tienda" else overdue_orders,
            "cards": cards,
            "store_home": store_home,
        }
        if not _user_hides_financials(conn, user):
            out_inicio["unexhibited_60d_cost_mxn"] = kpis.get("unexhibited_60d_cost_mxn", 0.0)
        if is_system_owner(user):
            out_inicio["sandbox_mode"] = get_odoo_adapter().mode == "sandbox"
        return out_inicio

    return cached_json_ok("inicio", _build, user, conn=conn)


# ---------------------------------------------------------------------------
# 2. Panel Maestro principal (GET /api/panel)
# ---------------------------------------------------------------------------

@panel_bp.route("/api/panel", methods=["GET"])
@auth_required("panel_maestro")
def get_panel():
    conn = get_db()
    user = g.current_user
    qs_key = "&".join(f"{k}={v}" for k, v in sorted(request.args.items()))
    with _UNDO_LOCK:
        can_undo = len(_UNDO_STACK.get(user["id"], ())) > 0
    photo_st = get_photo_index().get_status()
    photo_stamp = (
        photo_st.get("drive_last_scan_at"),
        photo_st.get("drive_indexed_files"),
        photo_st.get("local_last_scan_at"),
        photo_st.get("last_sync_at"),
    )

    def _build():
        cached_rows, sku_by_id, budgets = get_cached_panel_rows(conn)
        cat_meta_by_id = _load_creata_category_meta_map(conn)
        filtered_raw = _filter_panel_rows(cached_rows, request.args, user, cat_meta_by_id=cat_meta_by_id)

        group_by = (request.args.get("group_by") or "").strip()
        groups = _build_groups(filtered_raw, group_by)
        cat_arg = (request.args.get("category") or "").strip()
        top_bar_rows = (
            cached_rows
            if _is_fabric_category(cat_arg)
            else [r for r in cached_rows if not _is_fabric_category(r.get("category"))]
        )
        top_bar = _compute_top_bar(top_bar_rows, budgets)

        total_count = len(filtered_raw)
        page_arg = request.args.get("page", "").strip()
        page_size_arg = (request.args.get("page_size") or request.args.get("limit") or "").strip()
        page_num = int(page_arg) if page_arg.isdigit() and int(page_arg) > 0 else 1
        page_size = int(page_size_arg) if page_size_arg.isdigit() and int(page_size_arg) > 0 else 0

        if page_size > 0:
            start_idx = (page_num - 1) * page_size
            slice_raw = filtered_raw[start_idx : start_idx + page_size]
            has_more = (start_idx + page_size) < total_count
        else:
            slice_raw = filtered_raw
            has_more = False

        # Enriquecer y compactar (sin blobs de Ficha) solo las filas devueltas + último cambio de bitácora
        overlay_now = len(slice_raw) <= 300
        paged_rows = [
            _enrich_row_for_ui(r, sku_by_id, overlay_photos=overlay_now, slim_for_table=True)
            for r in slice_raw
        ]
        _attach_creata_category_fields(conn, paged_rows, meta_by_id=cat_meta_by_id)
        if len(paged_rows) <= 500:
            _attach_last_audit_map(conn, paged_rows)

        totals = {
            "count": total_count,
            "available_today": round(sum(float(r.get("available_today") or 0) for r in filtered_raw), 1),
            "incoming_qty": round(sum(float(r.get("incoming_qty") or 0) for r in filtered_raw), 1),
            "total_to_sell": round(sum(float(r.get("total_to_sell") or 0) for r in filtered_raw), 1),
            "order_qty": int(round(sum(float(r.get("order_qty") or 0) for r in filtered_raw))),
            "order_cbm": round(sum(float(r.get("order_cbm") or 0) for r in filtered_raw), 2),
            "order_cost": round(sum(float(r.get("order_cost") or 0) for r in filtered_raw), 2),
        }

        stores_rows = conn.execute("SELECT id, code, name, format, city FROM stores WHERE active = 1 ORDER BY id").fetchall()
        stores_list = [dict(s) for s in stores_rows]
        if user["role"] == "gerente_tienda" and user.get("store_id"):
            stores_list = [s for s in stores_list if s["id"] == int(user["store_id"])]

        filter_options = {
            "categories": sorted({r["category"] for r in cached_rows if r.get("category")}),
            "subcategories": sorted({r["subcategory"] for r in cached_rows if r.get("subcategory")}),
            "suppliers": sorted({r["supplier_name"] for r in cached_rows if r.get("supplier_name")}),
            "statuses": sorted({r["status"] for r in cached_rows if r.get("status")}),
            "creata_categories": list(CREATA_CATEGORIES),
            "formats": ["Creata", "Living", "Casa"],
            "cities": ["Cancún", "Playa del Carmen"],
            "stores": stores_list,
        }

        out_panel = {
            "tab": request.args.get("tab", "panel_maestro"),
            "top_bar": top_bar,
            "columns": _build_columns_for_user(conn, user),
            "rows": paged_rows,
            "total_count": total_count,
            "returned_count": len(paged_rows),
            "page": page_num,
            "page_size": page_size or total_count,
            "has_more": has_more,
            "groups": groups,
            "totals": totals,
            "filter_options": filter_options,
            "can_undo": can_undo,
        }
        if is_system_owner(user):
            out_panel["sandbox_mode"] = get_odoo_adapter().mode == "sandbox"
        return out_panel

    return cached_json_ok(
        f"panel:{qs_key}",
        _build,
        user,
        conn=conn,
        extra_stamp=(can_undo, photo_stamp),
    )


# ---------------------------------------------------------------------------
# 3. Ficha completa del producto (GET /api/products/<id>) — lectura puntual O(1)
# ---------------------------------------------------------------------------

@panel_bp.route("/api/products/<int:product_id>", methods=["GET"])
@auth_required("panel_maestro")
def get_product_detail(product_id: int):
    conn = get_db()
    user = g.current_user

    # Hidratación puntual de UN solo producto vía engines.pipeline.get_product_detail (<10 ms)
    raw_prod = engine_get_product_detail(conn, product_id)
    if raw_prod is None:
        return json_ok({"error": "Producto no encontrado.", "code": "not_found"}, user, status=404)

    sku_by_id: Dict[int, str] = {}
    rep_id = raw_prod.get("replaces_product_id")
    if rep_id:
        rep_row = conn.execute("SELECT sku FROM products WHERE id = ?", (int(rep_id),)).fetchone()
        if rep_row:
            sku_by_id[int(rep_id)] = rep_row["sku"]

    prod = _enrich_row_for_ui(raw_prod, sku_by_id, overlay_photos=True, slim_for_table=False)

    # Set modular + metadatos de categoría DOC 4 (lectura directa de `products`, siempre fresca tras edición)
    set_row = conn.execute(
        """
        SELECT set_number, set_role, set_qty_per_set, is_modular,
               creata_category, proposed_category, proposed_category_reason,
               proposed_category_status, category_pinned, category_pin_reason,
               category_review_date, base_product_id, category_last_changed_at
        FROM products
        WHERE id = ?
        """,
        (product_id,),
    ).fetchone()
    set_siblings: List[Dict[str, Any]] = []
    if set_row:
        prod["set_number"] = set_row["set_number"]
        prod["set_role"] = set_row["set_role"]
        prod["set_qty_per_set"] = int(set_row["set_qty_per_set"] or 1)
        prod["is_modular"] = bool(set_row["is_modular"])
        ccat = resolve_product_category({**prod, **dict(set_row)})
        prod["creata_category"] = ccat
        prod["creata_category_label"] = CREATA_CATEGORY_LABELS.get(ccat, ccat)
        prod["proposed_category"] = set_row["proposed_category"]
        prod["proposed_category_reason"] = set_row["proposed_category_reason"] or ""
        prod["proposed_category_status"] = set_row["proposed_category_status"] or ""
        prod["category_pinned"] = bool(set_row["category_pinned"])
        prod["category_pin_reason"] = set_row["category_pin_reason"] or ""
        prod["category_review_date"] = set_row["category_review_date"]
        prod["base_product_id"] = set_row["base_product_id"]
        prod["category_last_changed_at"] = set_row["category_last_changed_at"]
        if (set_row["set_number"] or "").strip():
            sib_rows = conn.execute(
                """
                SELECT id, sku, name, set_role, set_qty_per_set
                FROM products
                WHERE set_number = ? AND id <> ? AND archived = 0
                ORDER BY sku
                """,
                (set_row["set_number"], product_id),
            ).fetchall()
            set_siblings = [
                {
                    "id": s["id"],
                    "sku": s["sku"],
                    "name": s["name"],
                    "set_role": s["set_role"],
                    "set_qty_per_set": int(s["set_qty_per_set"] or 1),
                }
                for s in sib_rows
            ]

    is_current_fabric = _is_fabric_category(prod.get("category"))
    if is_current_fabric:
        prev_row = conn.execute(
            "SELECT MAX(product_id) FROM panel_cache WHERE product_id < ?", (product_id,)
        ).fetchone()
        next_row = conn.execute(
            "SELECT MIN(product_id) FROM panel_cache WHERE product_id > ?", (product_id,)
        ).fetchone()
    else:
        prev_row = conn.execute(
            """
            SELECT MAX(pc.product_id)
            FROM panel_cache pc
            JOIN products p ON p.id = pc.product_id
            WHERE pc.product_id < ?
              AND LOWER(TRIM(COALESCE(p.category, ''))) NOT IN ('telas', 'tela')
            """,
            (product_id,),
        ).fetchone()
        next_row = conn.execute(
            """
            SELECT MIN(pc.product_id)
            FROM panel_cache pc
            JOIN products p ON p.id = pc.product_id
            WHERE pc.product_id > ?
              AND LOWER(TRIM(COALESCE(p.category, ''))) NOT IN ('telas', 'tela')
            """,
            (product_id,),
        ).fetchone()
    prev_id = int(prev_row[0]) if prev_row and prev_row[0] is not None else None
    next_id = int(next_row[0]) if next_row and next_row[0] is not None else None

    declared_fabrics, related_fabrics = _get_related_fabrics_for_product(
        conn, product_id=product_id, user=user
    )

    # Historial en bitácora del producto
    hist_rows = conn.execute(
        """
        SELECT id, created_at, username, user_role, on_behalf_of, field_name, old_value, new_value, reason
        FROM audit_log
        WHERE product_id = ?
        ORDER BY id DESC LIMIT 80
        """,
        (product_id,),
    ).fetchall()
    history = [
        {
            "id": h["id"],
            "created_at": h["created_at"],
            "username": h["username"],
            "role": h["user_role"],
            "on_behalf_of": h["on_behalf_of"],
            "field": h["field_name"],
            "old_value": h["old_value"],
            "new_value": h["new_value"],
            "reason": h["reason"],
        }
        for h in hist_rows
    ]

    # Comentarios y tareas
    comm_rows = conn.execute(
        """
        SELECT id, entry_type, text, author_name, assignee_name, due_date, status, created_at
        FROM comments_tasks
        WHERE product_id = ?
        ORDER BY id DESC LIMIT 60
        """,
        (product_id,),
    ).fetchall()
    comments = [
        {
            "id": c["id"],
            "created_at": c["created_at"],
            "username": c["author_name"],
            "body": c["text"],
            "comment_type": c["entry_type"],
            "is_task": c["entry_type"] == "tarea",
            "assigned_to": c["assignee_name"],
            "due_date": c["due_date"],
            "resolved": c["status"] == "cerrada",
            "status": c["status"],
        }
        for c in comm_rows
    ]

    # Desempeño por tienda (combinando exhibition_status_by_store_id/by_store + per_store_sales)
    st_perf: List[Dict[str, Any]] = []
    st_map = prod.get("exhibition_status_by_store_id") or {
        v.get("store_id"): v
        for v in (prod.get("exhibition_status_by_store") or {}).values()
        if isinstance(v, dict) and v.get("store_id") is not None
    }
    sales_by_st = prod.get("per_store_sales") or {}
    sell_through = prod.get("sell_through") or {}
    for sid_key, st_info in st_map.items():
        sid = int(sid_key)
        if user["role"] == "gerente_tienda" and user.get("store_id") and sid != int(user["store_id"]):
            continue
        s_sales = sales_by_st.get(sid) or sales_by_st.get(str(sid)) or {}
        st_bod_map = prod.get("store_bodega_unexhibited_days") or {}
        st_bod_info = st_bod_map.get(sid) or st_bod_map.get(str(sid)) or {}
        st_perf.append(
            {
                "store_id": sid,
                "store_code": st_info.get("store_code"),
                "store_name": st_info.get("store_name"),
                "exhibition_state": st_info.get("state"),
                "allowed": st_info.get("allowed"),
                "floor_qty": st_info.get("floor_qty", 0),
                "warehouse_qty": st_info.get("warehouse_qty", 0),
                "store_bodega_unexhibited_days": st_bod_info.get("days", 0) if isinstance(st_bod_info, dict) else 0,
                "units_6m": s_sales.get("units_6m", 0),
                "avg_monthly": s_sales.get("avg_monthly", 0),
                "days_on_floor": st_info.get("days_on_floor_no_sale", 0),
                "days_no_sale": st_info.get("days_on_floor_no_sale", 0),
                "sell_through_30d": sell_through.get("d30_pct"),
                "sell_through_60d": sell_through.get("d60_pct"),
                "sell_through_90d": sell_through.get("d90_pct"),
            }
        )

    exh_return_flags: List[Dict[str, Any]] = []
    try:
        rf_rows = conn.execute(
            """
            SELECT uef.id, uef.qty, uef.floor_days, uef.flag_label, uef.returned_date,
                   s.name AS origin_store_name, l.name AS location_name
            FROM unit_exhibition_flags uef
            LEFT JOIN stores s ON s.id = uef.origin_store_id
            LEFT JOIN locations l ON l.id = uef.location_id
            WHERE uef.product_id = ? AND uef.active = 1
            ORDER BY uef.id DESC
            """,
            (product_id,),
        ).fetchall()
        exh_return_flags = [dict(r) for r in rf_rows]
    except Exception:
        exh_return_flags = []

    return json_ok(
        {
            "product": prod,
            "how_calculated": prod.get("how_calculated") or {},
            "chart_24m": prod.get("chart_24m") or [],
            "inventory_by_location": prod.get("inventory_by_location") or [],
            "open_orders": prod.get("open_orders") or [],
            "store_performance": st_perf,
            "sell_through": sell_through,
            "substitute_comparison": prod.get("substitute_comparison"),
            "commercial_analysis": prod.get("commercial_analysis") or {},
            "floor_display_events": prod.get("floor_display_events") or [],
            "eligible_display_stores": prod.get("eligible_display_stores") or [],
            "historical_list_prices": prod.get("historical_list_prices"),
            "exhibition_return_flags": exh_return_flags,
            "history": history,
            "category_history": get_product_category_history(conn, product_id),
            "set_siblings": set_siblings,
            "comments": comments,
            "product_fabrics_meta": declared_fabrics,
            "related_fabrics": related_fabrics,
            "prev_id": prev_id,
            "next_id": next_id,
        },
        user,
    )


@panel_bp.route("/api/products/<int:product_id>/exhibir-options", methods=["GET"])
@auth_required("panel_maestro")
def get_product_exhibir_options(product_id: int):
    """Devuelve las tiendas elegibles (obligatorias o permitidas con espacio) para el botón 'Exhibir'."""
    conn = get_db()
    user = g.current_user

    raw_prod = engine_get_product_detail(conn, product_id)
    if raw_prod is None:
        return json_ok({"error": "Producto no encontrado.", "code": "not_found"}, user, status=404)

    elig_raw = list(raw_prod.get("eligible_display_stores") or [])
    if user["role"] == "gerente_tienda" and user.get("store_id"):
        own_sid = int(user["store_id"])
        elig_raw = [s for s in elig_raw if int(s.get("store_id") or -1) == own_sid]

    def _elig_sort_key(s: Dict[str, Any]):
        ob = str(s.get("obligation") or "").lower()
        ob_rank = 0 if "obligator" in ob or "top" in ob else (1 if "permitid" in ob else 2)
        free = int(s.get("free_slots") or 0)
        return (0 if free > 0 else 1, ob_rank, -free, str(s.get("store_name") or ""))

    elig_raw.sort(key=_elig_sort_key)

    return json_ok(
        {
            "product_id": int(raw_prod["id"]),
            "sku": raw_prod.get("sku"),
            "name": raw_prod.get("name"),
            "category": raw_prod.get("category"),
            "status": raw_prod.get("status"),
            "days_without_display": raw_prod.get("days_without_display"),
            "unexhibited_variant": raw_prod.get("unexhibited_variant"),
            "unexhibited_color": raw_prod.get("unexhibited_color"),
            "unexhibited_action": raw_prod.get("unexhibited_action"),
            "unexhibited_qty": int(raw_prod.get("unexhibited_qty") or 0),
            "unexhibited_money_stopped": raw_prod.get("unexhibited_money_stopped", 0.0),
            "eligible_stores": elig_raw,
        },
        user,
    )


# ---------------------------------------------------------------------------
# 4. Edición de celdas (normal, protegida, en bloque, regresar al sugerido) y Deshacer
# ---------------------------------------------------------------------------

def _coerce_edit_value(db_col: str, value: Any, revert_to_suggested: bool) -> Any:
    if revert_to_suggested:
        if db_col in ("manual_order_qty", "manual_discount_pct", "is_top_manual"):
            return None
    if db_col in ("manual_order_qty", "manual_discount_pct", "cost", "list_price", "cbm"):
        if value is None or str(value).strip() == "":
            return None if db_col.startswith("manual_") else 0.0
        val = float(value)
        if val < 0:
            raise ValidationSecurityError(f"El valor de '{db_col}' no puede ser negativo.")
        return val
    if db_col in ("min_order_qty", "order_multiple", "production_days", "simplified_min_qty", "simplified_max_qty", "set_qty_per_set"):
        if value is None or str(value).strip() == "":
            return None if db_col in ("production_days", "simplified_min_qty", "simplified_max_qty") else 1
        val = int(round(float(value)))
        if val < 0:
            raise ValidationSecurityError(f"El valor de '{db_col}' no puede ser negativo.")
        return val
    if db_col == "status":
        sval = str(value or "").strip()
        if sval not in VALID_STATUSES:
            raise ValidationSecurityError(f"Estatus no válido: {sval}")
        return sval
    if db_col in ("allowed_formats_json", "allowed_cities_json", "characteristics_json"):
        if isinstance(value, list):
            items = [str(x).strip() for x in value if str(x).strip()]
        else:
            items = [x.strip() for x in str(value or "").split(",") if x.strip()]
        return json.dumps(items, ensure_ascii=False)
    if db_col == "is_top_manual":
        if value is None or str(value).strip() in ("", "auto", "automatico"):
            return None
        sval = str(value).strip().lower()
        return 1 if sval in ("1", "true", "si", "sí", "yes") else 0
    if db_col == "replaces_product_id":
        if value is None or str(value).strip() == "":
            return None
        return int(value)
    return str(value).strip() if value is not None else None


@panel_bp.route("/api/panel/edit", methods=["POST"])
@auth_required("panel_maestro")
def edit_panel_cells():
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}

    raw_edits = data.get("edits")
    if raw_edits is None and data.get("product_id") and data.get("field"):
        raw_edits = [
            {
                "product_id": data.get("product_id"),
                "field": data.get("field"),
                "value": data.get("value"),
                "revert_to_suggested": bool(data.get("revert_to_suggested")),
            }
        ]
    if not isinstance(raw_edits, list) or not raw_edits:
        raise ValidationSecurityError("No se recibieron cambios para guardar.")

    password = data.get("password")
    reason = data.get("reason") or ""
    params_resolver = load_param_resolver(conn)

    # 1. Validar permisos de TODOS los campos antes de escribir nada (atomicidad + RBAC estricto)
    any_protected = False
    on_behalf_of: Optional[str] = None
    cleaned_reason = reason.strip()
    validated_plan: List[Dict[str, Any]] = []

    for ed in raw_edits:
        pid = ed.get("product_id")
        ui_field = (ed.get("field") or "").strip()
        revert = bool(ed.get("revert_to_suggested"))
        if not pid or not ui_field:
            raise ValidationSecurityError("Cada edición requiere product_id y field.")
        mapping = EDIT_FIELD_MAP.get(ui_field)
        if not mapping:
            raise PermissionDeniedError(f"El campo '{ui_field}' no es editable desde el panel.")
        sec_field, db_col = mapping
        auth_info = authorize_field_edit(
            conn,
            user,
            sec_field,
            password=password,
            reason=reason,
        )
        if auth_info["level"] == "protegida":
            any_protected = True
            cleaned_reason = auth_info["reason"]
        if auth_info.get("on_behalf_of"):
            on_behalf_of = auth_info["on_behalf_of"]

        prod = conn.execute("SELECT * FROM products WHERE id = ?", (int(pid),)).fetchone()
        if not prod:
            raise ValidationSecurityError(f"Producto #{pid} no encontrado.")

        new_val = _coerce_edit_value(db_col, ed.get("value"), revert)
        raw_old_val = prod[db_col]
        audit_old_val = raw_old_val
        if db_col == "manual_discount_pct":
            if new_val is not None:
                try:
                    validate_discount_assignment(dict(prod), float(new_val), params_resolver)
                except DiscountOverrideRequired as exc:
                    if password and reason and reason.strip():
                        ov_auth = authorize_action(
                            conn,
                            user,
                            "discount_off_ladder",
                            password=password,
                            reason=reason,
                        )
                        any_protected = True
                        cleaned_reason = ov_auth["reason"]
                        if ov_auth.get("on_behalf_of"):
                            on_behalf_of = ov_auth["on_behalf_of"]
                        try:
                            validate_discount_assignment(
                                dict(prod),
                                float(new_val),
                                params_resolver,
                                override_authorized=True,
                            )
                        except ValueError as exc2:
                            raise ValidationSecurityError(str(exc2)) from exc2
                    else:
                        raise ValidationSecurityError(str(exc)) from exc
                except ValueError as exc:
                    raise ValidationSecurityError(str(exc)) from exc
            if raw_old_val is None:
                audit_old_val = prod["current_discount_pct"]
        prev_aux = {
            acol: prod[acol]
            for acol in _AUX_UNDO_COLUMNS.get(db_col, ())
            if acol in prod.keys()
        }
        validated_plan.append(
            {
                "product_id": int(pid),
                "ui_field": ui_field,
                "sec_field": sec_field,
                "db_col": db_col,
                "old_val": raw_old_val,
                "prev_aux": prev_aux,
                "audit_old_val": audit_old_val,
                "new_val": new_val,
                "revert": revert,
            }
        )

    # 2. Aplicar actualizaciones y registrar 1 renglón por producto en `audit_log`
    now = now_iso()
    today = today_iso()
    audit_entries: List[Dict[str, Any]] = []
    undo_items: List[Dict[str, Any]] = []
    updated_ids: List[int] = []

    for step in validated_plan:
        pid = step["product_id"]
        db_col = step["db_col"]
        new_val = step["new_val"]

        if db_col == "manual_order_qty":
            if new_val is None:
                conn.execute(
                    "UPDATE products SET manual_order_qty = NULL, manual_order_qty_by = NULL, manual_order_qty_at = NULL, manual_order_reason = NULL WHERE id = ?",
                    (pid,),
                )
            else:
                conn.execute(
                    "UPDATE products SET manual_order_qty = ?, manual_order_qty_by = ?, manual_order_qty_at = ?, manual_order_reason = ? WHERE id = ?",
                    (new_val, user["username"], now, cleaned_reason, pid),
                )
        elif db_col == "manual_discount_pct":
            if new_val is None:
                conn.execute(
                    "UPDATE products SET manual_discount_pct = NULL, manual_discount_by = NULL, manual_discount_at = NULL, manual_discount_reason = NULL WHERE id = ?",
                    (pid,),
                )
            else:
                conn.execute(
                    "UPDATE products SET manual_discount_pct = ?, manual_discount_by = ?, manual_discount_at = ?, manual_discount_reason = ? WHERE id = ?",
                    (new_val, user["username"], now, cleaned_reason, pid),
                )
        elif db_col == "status":
            extra_sql = ""
            extra_params: List[Any] = []
            if new_val == "Prueba":
                extra_sql = ", trial_start_date = COALESCE(trial_start_date, ?)"
                extra_params.append(today)
            elif new_val == "Rezagado":
                extra_sql = ", rezagado_start_date = COALESCE(rezagado_start_date, ?)"
                extra_params.append(today)
            elif new_val == "Baja":
                extra_sql = ", baja_date = COALESCE(baja_date, ?), baja_closing_note = ?"
                extra_params.extend([today, cleaned_reason])
            conn.execute(
                f"UPDATE products SET status = ?{extra_sql} WHERE id = ?",
                [new_val] + extra_params + [pid],
            )
        else:
            conn.execute(f"UPDATE products SET {db_col} = ? WHERE id = ?", (new_val, pid))

        updated_ids.append(pid)
        audit_entries.append(
            {
                "entity_type": "product",
                "entity_id": pid,
                "product_id": pid,
                "field_name": step["sec_field"],
                "old_value": step["audit_old_val"],
                "new_value": new_val,
            }
        )
        undo_items.append(
            {
                "product_id": pid,
                "db_col": db_col,
                "sec_field": step["sec_field"],
                "prev_val": step["old_val"],
                "prev_aux": step["prev_aux"],
            }
        )

    _, audit_ids = record_bulk_audit(
        conn,
        user=user,
        entries=audit_entries,
        reason=cleaned_reason or ("Regresar al sugerido" if any(s["revert"] for s in validated_plan) else "Edición en Panel Maestro"),
        on_behalf_of=on_behalf_of,
    )
    conn.commit()

    # Solo apilar en undo si no fueron celdas protegidas
    undo_token = None
    with _UNDO_LOCK:
        if not any_protected:
            undo_token = str(uuid.uuid4())
            stack = _UNDO_STACK[user["id"]]
            stack.append({"token": undo_token, "items": undo_items})
            if len(stack) > 25:
                del stack[:-25]
        can_undo_after = len(_UNDO_STACK.get(user["id"], ())) > 0

    updated_set = set(updated_ids)
    recompute_products_incremental(
        conn,
        updated_set,
        schedule_full_bg=not current_app.config.get("TESTING", False),
    )
    invalidate_caches()
    cached_rows, sku_by_id, budgets = get_cached_panel_rows(conn)
    updated_rows = [
        _enrich_row_for_ui(r, sku_by_id, overlay_photos=True, slim_for_table=True)
        for r in cached_rows
        if r["id"] in updated_set
    ]
    top_bar = _compute_top_bar(cached_rows, budgets)

    return json_ok(
        {
            "ok": True,
            "updated_ids": sorted(updated_set),
            "rows": updated_rows,
            "top_bar": top_bar,
            "undo_token": undo_token,
            "audit_ids": audit_ids,
            "can_undo": can_undo_after,
        },
        user,
    )


_AUX_UNDO_COLUMNS: Dict[str, Tuple[str, ...]] = {
    "manual_order_qty": (
        "manual_order_qty_by",
        "manual_order_qty_at",
        "manual_order_reason",
    ),
    "manual_discount_pct": (
        "manual_discount_by",
        "manual_discount_at",
        "manual_discount_reason",
    ),
    "status": (
        "trial_start_date",
        "rezagado_start_date",
        "baja_date",
        "baja_closing_note",
    ),
}
_ALLOWED_UNDO_DB_COLS = frozenset(col for _, col in EDIT_FIELD_MAP.values())


@panel_bp.route("/api/panel/undo", methods=["POST"])
@auth_required("panel_maestro")
def undo_panel_edit():
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    req_token = data.get("undo_token")

    with _UNDO_LOCK:
        stack = _UNDO_STACK.get(user["id"], [])
        if not stack:
            raise ValidationSecurityError("No hay cambios recientes para deshacer.")
        candidate_entry = None
        if req_token:
            for idx in range(len(stack) - 1, -1, -1):
                if stack[idx]["token"] == req_token:
                    candidate_entry = stack[idx]
                    break
        if candidate_entry is None:
            candidate_entry = stack[-1]

    # Revalidar permiso vigente del campo antes de deshacer
    on_behalf_of: Optional[str] = None
    for item in candidate_entry["items"]:
        db_col = item["db_col"]
        sec_field = item["sec_field"]
        if db_col not in _ALLOWED_UNDO_DB_COLS:
            raise PermissionDeniedError(f"Columna no permitida al deshacer: {db_col}")
        access = get_field_access_for_user(conn, user, sec_field)
        if not access.get("editable"):
            raise PermissionDeniedError(
                f"No tienes permiso vigente para deshacer cambios en '{sec_field}'."
            )
        if access.get("on_behalf_of"):
            on_behalf_of = access["on_behalf_of"]
        if access.get("requires_password"):
            auth_info = authorize_field_edit(
                conn,
                user,
                sec_field,
                password=data.get("password"),
                reason=data.get("reason") or "Deshacer cambio en Panel Maestro",
            )
            if auth_info.get("on_behalf_of"):
                on_behalf_of = auth_info["on_behalf_of"]

    with _UNDO_LOCK:
        stack = _UNDO_STACK.get(user["id"], [])
        entry = None
        target_token = candidate_entry["token"]
        for idx in range(len(stack) - 1, -1, -1):
            if stack[idx]["token"] == target_token:
                entry = stack.pop(idx)
                break
        if entry is None:
            raise ValidationSecurityError("No hay cambios recientes para deshacer.")
        can_undo_left = len(stack) > 0

    reverted_ids: List[int] = []
    audit_entries: List[Dict[str, Any]] = []
    for item in entry["items"]:
        pid = item["product_id"]
        db_col = item["db_col"]
        prev_val = item["prev_val"]
        cur_row = conn.execute(f"SELECT {db_col} FROM products WHERE id = ?", (pid,)).fetchone()
        cur_val = cur_row[db_col] if cur_row else None

        allowed_aux = _AUX_UNDO_COLUMNS.get(db_col, ())
        raw_prev_aux = item.get("prev_aux")
        set_parts = [f"{db_col} = ?"]
        set_vals: List[Any] = [prev_val]
        if isinstance(raw_prev_aux, dict):
            for acol in allowed_aux:
                if acol in raw_prev_aux:
                    set_parts.append(f"{acol} = ?")
                    set_vals.append(raw_prev_aux[acol])
        elif prev_val is None and allowed_aux and db_col in ("manual_order_qty", "manual_discount_pct"):
            for acol in allowed_aux:
                set_parts.append(f"{acol} = NULL")

        conn.execute(
            f"UPDATE products SET {', '.join(set_parts)} WHERE id = ?",
            (*set_vals, pid),
        )
        reverted_ids.append(pid)
        audit_entries.append(
            {
                "entity_type": "product",
                "entity_id": pid,
                "product_id": pid,
                "field_name": item["sec_field"],
                "old_value": cur_val,
                "new_value": prev_val,
            }
        )

    record_bulk_audit(
        conn,
        user=user,
        entries=audit_entries,
        reason="Deshacer cambio en Panel Maestro",
        on_behalf_of=on_behalf_of,
    )
    conn.commit()
    recompute_products_incremental(
        conn,
        set(reverted_ids),
        schedule_full_bg=not current_app.config.get("TESTING", False),
    )
    invalidate_caches()
    cached_rows, _, budgets = get_cached_panel_rows(conn)
    top_bar = _compute_top_bar(cached_rows, budgets)

    return json_ok(
        {
            "ok": True,
            "reverted_ids": sorted(set(reverted_ids)),
            "top_bar": top_bar,
            "can_undo": can_undo_left,
        },
        user,
    )


# ---------------------------------------------------------------------------
# 5. Vistas guardadas por rol y personales
# ---------------------------------------------------------------------------

@panel_bp.route("/api/views", methods=["GET"])
@auth_required("panel_maestro")
def list_saved_views():
    conn = get_db()
    user = g.current_user
    rows = conn.execute(
        """
        SELECT * FROM saved_views
        WHERE owner_user_id = ? OR role_scope = ? OR role_scope IS NULL
        ORDER BY is_default DESC, id ASC
        """,
        (user["id"], user["role"]),
    ).fetchall()
    views = []
    for r in rows:
        try:
            cfg = json.loads(r["config_json"] or "{}")
        except Exception:
            cfg = {}
        views.append(
            {
                "id": r["id"],
                "name": r["name"],
                "scope": "personal" if r["owner_user_id"] else "role",
                "role_scope": r["role_scope"],
                "is_default": bool(r["is_default"]),
                "can_delete": r["owner_user_id"] == user["id"] or user["role"] == "administrador",
                **cfg,
            }
        )
    if not any((v.get("name") or "").strip().lower() == "sin exhibir" for v in views):
        views.append(
            {
                "id": "sin_exhibir",
                "name": "Sin exhibir",
                "scope": "role",
                "role_scope": None,
                "is_default": False,
                "can_delete": False,
                "blocks": ["producto", "exhibicion", "inventario"],
                "filters": {"unexhibited_only": True},
                "sort_by": "days_without_display",
                "sort_dir": "desc",
            }
        )
    return json_ok({"views": views}, user)


@panel_bp.route("/api/views", methods=["POST"])
@auth_required("panel_maestro")
def save_view():
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        raise ValidationSecurityError("Indica un nombre para la vista.")

    raw_scope = (data.get("scope") or "personal").strip().lower()
    scope = "personal" if raw_scope in ("personal", "user", "") else raw_scope
    if scope != "personal" and user["role"] not in ("direccion", "administrador"):
        raise PermissionDeniedError(
            "Solo Dirección o Administrador pueden crear vistas compartidas por rol."
        )
    owner_user_id = user["id"] if scope == "personal" else None
    if scope == "personal":
        role_scope = None
    elif scope in ("global", "all", "todos") and not data.get("role") and not data.get("role_scope"):
        role_scope = None
    else:
        raw_role = data.get("role") or data.get("role_scope") or (user["role"] if scope == "role" else scope)
        role_scope = str(raw_role).strip()
        if role_scope not in ROLES:
            raise ValidationSecurityError(f"Rol no válido para vista compartida: {role_scope}")
    cfg = {
        "columns": data.get("columns") or [],
        "open_blocks": data.get("open_blocks") or [],
        "filters": data.get("filters") or {},
        "sort": data.get("sort") or [],
        "group_by": data.get("group_by") or "",
    }
    if data.get("sort_by"):
        cfg["sort_by"] = str(data["sort_by"])
    if data.get("sort_dir"):
        cfg["sort_dir"] = str(data["sort_dir"])
    now = now_iso()
    cur = conn.execute(
        """
        INSERT INTO saved_views (name, owner_user_id, role_scope, is_default, config_json, created_at, updated_at)
        VALUES (?, ?, ?, 0, ?, ?, ?)
        """,
        (name, owner_user_id, role_scope, json.dumps(cfg, ensure_ascii=False), now, now),
    )
    conn.commit()
    return json_ok({"ok": True, "id": int(cur.lastrowid), "name": name, "scope": scope, **cfg}, user, status=201)


@panel_bp.route("/api/views/<int:view_id>", methods=["DELETE"])
@auth_required("panel_maestro")
def delete_view(view_id: int):
    conn = get_db()
    user = g.current_user
    row = conn.execute("SELECT * FROM saved_views WHERE id = ?", (view_id,)).fetchone()
    if not row:
        return json_ok({"error": "Vista no encontrada.", "code": "not_found"}, user, status=404)
    if row["owner_user_id"] != user["id"] and user["role"] != "administrador":
        raise PermissionDeniedError("Solo puedes eliminar tus propias vistas guardadas.")
    conn.execute("DELETE FROM saved_views WHERE id = ?", (view_id,))
    conn.commit()
    return json_ok({"ok": True, "id": view_id}, user)


# ---------------------------------------------------------------------------
# 6. Alta de producto / candidato (pasa por odoo_adapter sandbox)
# ---------------------------------------------------------------------------

@panel_bp.route("/api/products", methods=["POST"])
@auth_required("panel_maestro")
def create_product():
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    auth_info = authorize_action(
        conn,
        user,
        "product_create",
        password=data.get("password"),
        reason=data.get("reason") or "Alta de producto en Panel Maestro",
    )

    sku = (data.get("sku") or "").strip().upper()
    name = (data.get("name") or "").strip()
    category = (data.get("category") or "").strip()
    model_name = (data.get("model") or data.get("model_name") or name).strip()
    supplier_id = data.get("supplier_id")
    if not sku or not name or not category:
        raise ValidationSecurityError("Faltan campos obligatorios: clave (sku), nombre y categoría.")

    if not supplier_id:
        sup_row = conn.execute("SELECT id FROM suppliers ORDER BY id LIMIT 1").fetchone()
        supplier_id = sup_row["id"] if sup_row else None
    if not supplier_id:
        raise ValidationSecurityError("No hay proveedor asignado para el producto.")

    raw_creata_cat = data.get("creata_category")
    raw_base_pid = data.get("base_product_id")
    raw_status = (data.get("status") or "").strip()

    if raw_creata_cat not in (None, ""):
        creata_cat, base_product_id = validate_onboarding_category(
            conn,
            raw_creata_cat,
            base_product_id=raw_base_pid,
        )
        if raw_status and raw_status in VALID_STATUSES:
            status = raw_status
        else:
            status, _ = map_category_to_legacy_status(creata_cat, current_status="Candidato")
    else:
        status = raw_status if raw_status in VALID_STATUSES else "Candidato"
        creata_cat = resolve_product_category(
            {
                "status": status,
                "base_product_id": raw_base_pid if raw_base_pid not in (None, "") else None,
                "category": category,
                "name": name,
            }
        )
        if creata_cat == "SPEC":
            _, base_product_id = validate_onboarding_category(conn, "SPEC", base_product_id=raw_base_pid)
        else:
            base_product_id = int(raw_base_pid) if raw_base_pid not in (None, "") else None

    list_price = float(data.get("list_price") or 0.0)
    cost = float(data.get("supplier_cost") or data.get("cost") or 0.0)
    cbm = float(data["cbm"]) if data.get("cbm") not in (None, "") else None
    prod_days = int(data["production_days"]) if data.get("production_days") not in (None, "") else None
    replaces_id = int(data["replaces_product_id"]) if data.get("replaces_product_id") not in (None, "") else None
    raw_replaces_sku = (data.get("replaces_product_sku") or "").strip()
    if replaces_id is None and raw_replaces_sku:
        rep_row = conn.execute(
            "SELECT id FROM products WHERE UPPER(TRIM(sku)) = UPPER(?)",
            (raw_replaces_sku,),
        ).fetchone()
        if not rep_row:
            raise ValidationSecurityError(
                f"No existe el producto a sustituir con clave '{raw_replaces_sku}'."
            )
        replaces_id = int(rep_row["id"])

    try:
        cur = conn.execute(
            """
            INSERT INTO products (
                sku, supplier_sku, photo_key, name, dimensions, category, catalog_subcategory,
                model_name, collection_name, supplier_id, cost, list_price, cbm, production_days,
                min_order_qty, order_multiple, status, creata_category, base_product_id,
                replaces_product_id, created_at, onboarding_approved
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            """,
            (
                sku,
                data.get("supplier_sku") or sku,
                data.get("photo_key") or sku.lower(),
                name,
                data.get("dimensions") or "",
                category,
                data.get("subcategory") or "",
                model_name,
                data.get("collection") or "",
                int(supplier_id),
                cost,
                list_price,
                cbm,
                prod_days,
                int(data.get("min_order_qty") or 1),
                int(data.get("order_multiple") or 1),
                status,
                creata_cat,
                base_product_id,
                replaces_id,
                now_iso(),
            ),
        )
    except sqlite3.IntegrityError:
        raise ValidationSecurityError(f"La clave '{sku}' ya existe en el catálogo.")
    new_pid = int(cur.lastrowid)

    sandbox_doc = get_odoo_adapter().register_product_sync(
        conn,
        product_id=new_pid,
        sku=sku,
        name=name,
        created_by=user["username"],
    )
    record_audit(
        conn,
        user=user,
        entity_type="product",
        entity_id=new_pid,
        product_id=new_pid,
        field_name="product_create",
        old_value="",
        new_value=f"{sku} — {name} ({status} / {creata_cat})",
        reason=auth_info["reason"] or "Alta de producto",
        on_behalf_of=auth_info["on_behalf_of"],
    )
    conn.commit()
    pipe = trigger_recompute(conn)
    new_row = dict(pipe["panel_by_product"].get(new_pid, {"id": new_pid, "sku": sku, "name": name}))
    new_row["creata_category"] = creata_cat
    new_row["creata_category_label"] = CREATA_CATEGORY_LABELS.get(creata_cat, creata_cat)
    new_row["base_product_id"] = base_product_id
    return json_ok({"ok": True, "product": new_row, "sandbox_doc": sandbox_doc}, user, status=201)


# ---------------------------------------------------------------------------
# 7. Comentarios / tareas y retroalimentación de Análisis comercial
# ---------------------------------------------------------------------------

@panel_bp.route("/api/products/<int:product_id>/comments", methods=["POST"])
@auth_required("panel_maestro")
def add_product_comment(product_id: int):
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    body = (data.get("body") or data.get("text") or "").strip()
    if not body:
        raise ValidationSecurityError("Escribe un comentario antes de guardar.")

    authorize_field_edit(conn, user, "comments")
    prod = conn.execute("SELECT id FROM products WHERE id = ?", (product_id,)).fetchone()
    if not prod:
        return json_ok({"error": "Producto no encontrado.", "code": "not_found"}, user, status=404)

    is_task = bool(data.get("is_task"))
    entry_type = "tarea" if is_task else "comentario"
    assignee_name = (data.get("assigned_role") or data.get("assigned_to") or "").strip() or None
    due_date = (data.get("due_date") or "").strip() or None
    now = now_iso()

    cur = conn.execute(
        """
        INSERT INTO comments_tasks (
            product_id, entry_type, text, author_id, author_name,
            assignee_name, due_date, status, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'abierta', ?, ?)
        """,
        (product_id, entry_type, body, user["id"], user["full_name"] or user["username"], assignee_name, due_date, now, now),
    )
    cid = int(cur.lastrowid)
    record_audit(
        conn,
        user=user,
        entity_type="comment",
        entity_id=cid,
        product_id=product_id,
        field_name=entry_type,
        old_value="",
        new_value=body[:200],
        reason="Registro de comentario/tarea",
    )
    conn.commit()
    invalidate_caches()
    return json_ok(
        {
            "ok": True,
            "comment": {
                "id": cid,
                "product_id": product_id,
                "created_at": now,
                "username": user["full_name"] or user["username"],
                "body": body,
                "is_task": is_task,
                "assigned_to": assignee_name,
                "due_date": due_date,
                "status": "abierta",
            },
        },
        user,
        status=201,
    )


@panel_bp.route("/api/products/<int:product_id>/analysis-feedback", methods=["POST"])
@auth_required("panel_maestro")
def save_analysis_feedback(product_id: int):
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    useful = 1 if data.get("useful", data.get("helpful", True)) else 0
    note = (data.get("note") or data.get("comment") or "").strip()
    tag = (data.get("analysis_tag") or "").strip()

    cur = conn.execute(
        """
        INSERT INTO analysis_feedback (product_id, analysis_tag, helpful, comment, user_id, username, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (product_id, tag, useful, note, user["id"], user["username"], now_iso()),
    )
    conn.commit()
    return json_ok({"ok": True, "id": int(cur.lastrowid), "useful": bool(useful)}, user, status=201)


# ---------------------------------------------------------------------------
# 8. Exportación a Excel (.xlsx) con las 2 fotos embebidas en memoria
# ---------------------------------------------------------------------------

@panel_bp.route("/api/export/excel", methods=["GET"])
@auth_required("panel_maestro")
def export_panel_excel():
    conn = get_db()
    user = g.current_user
    cached_rows = load_cached_panel(conn)
    sku_by_id = {r["id"]: r["sku"] for r in cached_rows}
    enriched = [_enrich_row_for_ui(r, sku_by_id) for r in cached_rows]
    filtered = _filter_panel_rows(enriched, request.args, user)

    # Sanitizar filas para gerente_tienda ANTES de armar el Excel
    sanitized_rows = sanitize_payload_for_user(filtered, user)
    columns = _build_columns_for_user(conn, user)

    hide_fin = _user_hides_financials(conn, user)
    req_cols = request.args.get("columns", "").strip()
    if req_cols:
        wanted = {c.strip() for c in req_cols.split(",") if c.strip()}
        export_cols = [c for c in columns if c["key"] in wanted]
    else:
        export_cols = []
        for c in columns:
            if c["default_visible"]:
                export_cols.append(c)
            elif c["key"] == "unexhibited_money_stopped" and not hide_fin:
                export_cols.append(c)
    if not export_cols:
        export_cols = [c for c in columns if c["default_visible"]]
    if hide_fin:
        export_cols = [c for c in export_cols if c["key"] != "unexhibited_money_stopped"]

    include_photos = request.args.get("include_photos", "1").strip().lower() not in ("0", "false", "no")
    # Resolver local/Drive en RAM para URLs `/api/photos/local/<rel>` y `/api/photos/drive/<file_id>` (cero copias en disco)
    photo_idx = get_photo_index()
    drive_id_re = re.compile(r"^[A-Za-z0-9_-]{8,128}$")

    def _resolve_local_photo_bytes(url: str) -> Optional[bytes]:
        if url.startswith("/api/photos/local/"):
            rel = url[len("/api/photos/local/"):]
            thumb = photo_idx.get_local_thumbnail_bytes(rel, max_size=(80, 80))
            return thumb[0] if thumb else None
        if url.startswith("/api/photos/drive/"):
            fid = url[len("/api/photos/drive/"):].split("?", 1)[0]
            if not drive_id_re.fullmatch(fid):
                return None
            thumb = photo_idx.get_drive_thumbnail_bytes(fid, max_size=(80, 80))
            return thumb[0] if thumb else None
        return None

    # Evitar tiempos excesivos si se exportan miles de filas sin filtrar
    effective_photos = include_photos and len(sanitized_rows) <= 250
    stream = export_panel_to_excel(
        sanitized_rows,
        export_cols,
        include_photos=effective_photos,
        title=f"Panel Maestro CREATA ({request.args.get('tab', 'panel_maestro')})",
        local_photo_resolver=_resolve_local_photo_bytes,
    )
    filename = f"panel_maestro_creata_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
    return send_file(
        stream,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name=filename,
    )


# ---------------------------------------------------------------------------
# 9. Fotos 100% SOLO LECTURA: Google Drive Cotizacipón (principal) y fallback local RAM
# ---------------------------------------------------------------------------

@panel_bp.route("/api/photos/sync", methods=["POST"])
@auth_required("configuracion")
def sync_github_photos():
    """Sincroniza en solo lectura el índice de fotos (Google Drive Cotizacipón como fuente primaria).

    Exclusivo del propietario técnico del sistema (Kevin Reyna).
    """
    conn = get_db()
    user = g.current_user
    check_system_owner(user)
    data = request.get_json(silent=True) or {}
    include_drive = bool(data.get("include_drive", True))
    include_local = bool(data.get("include_local", False))
    include_github = bool(data.get("include_github", True))
    force = bool(data.get("force", True))

    idx = get_photo_index()
    status = idx.sync_now(
        timeout=12.0,
        include_drive=include_drive,
        include_local=include_local,
        include_github=include_github,
        force=force,
    )
    persisted_rows = 0
    if hasattr(idx, "persist_to_db"):
        try:
            persisted_rows = int(idx.persist_to_db(conn) or 0)
        except Exception:
            persisted_rows = 0
    invalidate_caches()

    # Contar cuántos productos del catálogo hacen match en vivo (Prioridad 1 Drive Cotizacipón / Prioridad 2 Fallback local)
    prods = conn.execute("SELECT sku, photo_key, supplier_sku, name FROM products WHERE archived = 0").fetchall()
    matched = 0
    matched_github = 0
    matched_local = 0
    matched_drive = 0
    matched_finish = 0
    for p in prods:
        info = idx.get_photos_for_product(
            p["sku"],
            photo_key=p["photo_key"],
            supplier_sku=p["supplier_sku"],
            product_name=p["name"] or "",
            auto_sync=False,
        )
        if info.get("has_product_photo"):
            matched += 1
            if info.get("source") == "google_drive":
                matched_drive += 1
            elif info.get("source") == "local_cotizacion":
                matched_local += 1
            elif info.get("source") == "github":
                matched_github += 1
        if info.get("has_finish_photo"):
            matched_finish += 1

    return json_ok(
        {
            "ok": True,
            "enabled": True,
            "disabled": False,
            "primary_source": status.get("primary_source", "google_drive"),
            "mode": status.get("mode", "solo_lectura_drive_ram"),
            "drive_folder_id": status.get("drive_folder_id"),
            "drive_configured": bool(status.get("drive_configured")),
            "drive_indexed_files": int(status.get("drive_indexed_files", 0)),
            "drive_indexed_skus": int(status.get("drive_indexed_skus", 0)),
            "drive_finish_files": int(status.get("drive_finish_files", 0)),
            "drive_last_scan_at": status.get("drive_last_scan_at"),
            "drive_photos": status.get("drive_photos", {}),
            "swatches_by_folder": status.get("swatches_by_folder", {}),
            "persisted_cache_rows": persisted_rows,
            "repo": status["repo"],
            "indexed_count": status["indexed_files"],
            "indexed_files": status["indexed_files"],
            "indexed_keys": status["indexed_keys"],
            "keys_with_finish": status["keys_with_finish"],
            "local_indexed_files": status.get("local_indexed_files", 0),
            "local_indexed_skus": status.get("local_indexed_skus", 0),
            "local_last_scan_at": status.get("local_last_scan_at"),
            "matched_products": matched,
            "matched_drive": matched_drive,
            "matched_local": matched_local,
            "matched_github": matched_github,
            "matched_with_finish": matched_finish,
            "last_sync_at": status["last_sync_at"],
            "not_modified": status.get("not_modified", False),
            "last_error": status.get("last_error"),
        },
        user,
    )


_DRIVE_FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")


@panel_bp.route("/api/photos/drive/<file_id>", methods=["GET"])
@auth_required()
def stream_drive_photo(file_id: str):
    """Streaming SOLO LECTURA desde Google Drive (nube/Render): miniatura WebP/JPEG en RAM, 0 copias."""
    if not _DRIVE_FILE_ID_RE.fullmatch(file_id or ""):
        abort(404)
    idx = get_photo_index()
    max_sz = (1200, 1200) if request.args.get("full") in ("1", "true", "si") else (360, 360)
    thumb = idx.get_drive_thumbnail_bytes(file_id, max_size=max_sz)
    if thumb is None:
        abort(404)
    data_bytes, mimetype = thumb
    return Response(
        data_bytes,
        mimetype=mimetype,
        headers={"Cache-Control": "public, max-age=86400"},
    )


@panel_bp.route("/api/photos/local/<path:rel_path>", methods=["GET"])
@auth_required()
def stream_local_photo(rel_path: str):
    """Streaming SOLO LECTURA desde Cotizacipón: miniatura en RAM por defecto, o full si `?full=1`."""
    idx = get_photo_index()
    if request.args.get("full") in ("1", "true", "si"):
        resolved = idx.resolve_local_readonly_path(rel_path)
        if resolved is None:
            abort(404)
        resp = send_file(str(resolved), conditional=True)
        resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp

    thumb = idx.get_local_thumbnail_bytes(rel_path, max_size=(360, 360))
    if thumb is None:
        resolved = idx.resolve_local_readonly_path(rel_path)
        if resolved is None:
            abort(404)
        resp = send_file(str(resolved), conditional=True)
        resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp

    data_bytes, mimetype = thumb
    return Response(
        data_bytes,
        mimetype=mimetype,
        headers={"Cache-Control": "public, max-age=86400"},
    )


# ---------------------------------------------------------------------------
# 10. Categorización única de productos (Complemento 22 dic 2026 — DOC 4)
# ---------------------------------------------------------------------------

MAX_CATEGORY_XLSX_BYTES = 10 * 1024 * 1024


def _require_category_management_authority(conn: sqlite3.Connection, user: Dict[str, Any]) -> None:
    """Exige rol Comercial o Dirección (o permiso/suplencia vigente) para recalcular o cargar categorías."""
    if is_system_owner(user) or user.get("role") in ("gerente_comercial", "direccion"):
        return
    if has_action_permission(conn, user, "category_proposal_confirm") or has_action_permission(
        conn, user, "category_proposal_approve_top_exmae"
    ):
        return
    uid = user.get("id")
    if uid:
        for d in get_active_delegations(conn, int(uid)):
            if d.get("scope_role") in ("gerente_comercial", "direccion"):
                return
    raise PermissionDeniedError(
        "Solo Gerente comercial o Dirección pueden recalcular o importar propuestas de categoría."
    )


@panel_bp.route("/api/categories/proposals", methods=["GET"])
@auth_required("panel_maestro")
def list_category_proposals():
    """Lista productos con categoría propuesta pendiente o con fecha de revisión vencida (DOC 4 Sec. 5.3/5.9)."""
    conn = get_db()
    user = g.current_user
    hide_fin = _user_hides_financials(conn, user)
    today = today_iso()

    status_filter = (request.args.get("status") or "").strip().lower()
    raw_prop_f = (request.args.get("proposed_category") or "").strip()
    prop_f = normalize_creata_category(raw_prop_f) if raw_prop_f else ""
    raw_cur_f = (request.args.get("current_category") or "").strip()
    cur_f = normalize_creata_category(raw_cur_f) if raw_cur_f else ""
    only_review_due = str(request.args.get("only_review_due") or "").strip().lower() in ("1", "true", "si")
    only_direccion = str(request.args.get("only_direccion") or "").strip().lower() in ("1", "true", "si")

    loc_types = sorted(INTERNAL_STOCK_LOCATION_TYPES)
    ph_lt = ",".join("?" for _ in loc_types)
    stock_rows = conn.execute(
        f"""
        SELECT ib.product_id, COALESCE(SUM(MAX(ib.qty_physical, 0)), 0) AS qty
        FROM inventory_balances ib
        JOIN locations l ON l.id = ib.location_id
        WHERE l.active = 1 AND l.location_type IN ({ph_lt})
        GROUP BY ib.product_id
        """,
        loc_types,
    ).fetchall()
    stock_by_pid = {int(r["product_id"]): float(r["qty"] or 0.0) for r in stock_rows}

    rows = conn.execute(
        """
        SELECT id, sku, name, category, status, is_top_manual, base_product_id, cost,
               creata_category, proposed_category, proposed_category_reason,
               proposed_category_at, proposed_category_status, proposed_category_rejected_month,
               category_pinned, category_pin_reason, category_review_date, category_last_changed_at
        FROM products
        WHERE archived = 0
          AND (
              proposed_category_status IN ('pendiente_comercial', 'pendiente_direccion', 'rechazada')
              OR (proposed_category IS NOT NULL AND proposed_category <> COALESCE(creata_category, ''))
              OR (category_pinned = 1 AND category_review_date IS NOT NULL AND substr(category_review_date, 1, 10) <= ?)
          )
        ORDER BY sku
        """,
        (today,),
    ).fetchall()

    proposals: List[Dict[str, Any]] = []
    counts_by_status: Dict[str, int] = defaultdict(int)
    counts_by_proposed: Dict[str, int] = defaultdict(int)

    for r in rows:
        d = dict(r)
        pid = int(d["id"])
        cur_cat = resolve_product_category(d)
        prop_cat = normalize_creata_category(d.get("proposed_category")) or cur_cat
        prop_st = (d.get("proposed_category_status") or "").strip()
        rev_date = (d.get("category_review_date") or "").strip()[:10] or None
        review_due = bool(int(d.get("category_pinned") or 0) == 1 and rev_date and rev_date <= today)

        if not status_filter:
            if prop_st == "rechazada" and not review_due:
                continue
        elif status_filter != "all" and prop_st.lower() != status_filter:
            continue

        req_dir = (cur_cat in DIRECCION_APPROVAL_CATEGORIES) or (prop_cat in DIRECCION_APPROVAL_CATEGORIES)
        if prop_f and prop_cat != prop_f:
            continue
        if cur_f and cur_cat != cur_f:
            continue
        if only_review_due and not review_due:
            continue
        if only_direccion and not req_dir:
            continue

        stock_qty = int(round(stock_by_pid.get(pid, 0.0)))
        item: Dict[str, Any] = {
            "product_id": pid,
            "sku": d["sku"],
            "name": d["name"],
            "category": d["category"],
            "current_category": cur_cat,
            "current_category_label": CREATA_CATEGORY_LABELS.get(cur_cat, cur_cat),
            "proposed_category": prop_cat,
            "proposed_category_label": CREATA_CATEGORY_LABELS.get(prop_cat, prop_cat),
            "proposed_category_reason": d.get("proposed_category_reason") or "",
            "proposed_category_at": d.get("proposed_category_at"),
            "proposed_category_status": prop_st,
            "proposed_category_rejected_month": d.get("proposed_category_rejected_month"),
            "category_pinned": bool(d.get("category_pinned")),
            "category_pin_reason": d.get("category_pin_reason") or "",
            "category_review_date": rev_date,
            "review_due": review_due,
            "base_product_id": d.get("base_product_id"),
            "category_last_changed_at": d.get("category_last_changed_at"),
            "requires_direccion_approval": req_dir,
            "stock_qty": stock_qty,
        }
        if not hide_fin:
            item["inventory_value"] = round(stock_qty * float(d.get("cost") or 0.0), 2)
        proposals.append(item)
        counts_by_status[prop_st or ("revision_vencida" if review_due else "pendiente")] += 1
        counts_by_proposed[prop_cat] += 1

    proposals.sort(
        key=lambda x: (
            0 if x["requires_direccion_approval"] else 1,
            0 if x["review_due"] else 1,
            -(x.get("inventory_value") or 0.0),
            x["sku"],
        )
    )

    return json_ok(
        {
            "ok": True,
            "as_of": today,
            "total": len(proposals),
            "counts_by_status": dict(counts_by_status),
            "counts_by_proposed": dict(counts_by_proposed),
            "proposals": proposals,
        },
        user,
    )


@panel_bp.route("/api/categories/recalculate", methods=["POST"])
@auth_required("panel_maestro")
def recalculate_categories():
    """Recalcula propuestas de categoría DOC 4 sin alterar la categoría vigente hasta aprobación."""
    conn = get_db()
    user = g.current_user
    _require_category_management_authority(conn, user)

    data = request.get_json(silent=True) or {}
    mode = (data.get("mode") or "stable").strip().lower()
    if mode not in ("stable", "initial_10step"):
        raise ValidationSecurityError("`mode` debe ser 'stable' o 'initial_10step'.")

    raw_as_of = (data.get("as_of") or "").strip()
    as_of_dt = None
    if raw_as_of:
        as_of_dt = parse_date(raw_as_of)
        if as_of_dt is None:
            raise ValidationSecurityError("`as_of` debe tener formato YYYY-MM-DD.")

    write_proposals = bool(data.get("write_proposals", True))
    force_repropose = bool(data.get("force_repropose", False))
    only_new_60d = bool(data.get("only_new_60d", False))

    result = compute_category_proposals(
        conn,
        as_of=as_of_dt,
        mode=mode,
        write_proposals=write_proposals,
        force_repropose=force_repropose,
        only_new_60d=only_new_60d,
    )

    if write_proposals:
        record_audit(
            conn,
            user=user,
            entity_type="category_recalculate",
            field_name=mode,
            old_value="",
            new_value=f"evaluated={result['total_evaluated']},proposals={result['proposals_count']},as_of={result['as_of']}",
            reason=(data.get("reason") or f"Recálculo de propuestas de categoría ({mode})").strip()[:280],
        )
        conn.commit()
        invalidate_caches()

    if _user_hides_financials(conn, user):
        for pr in result.get("proposals") or []:
            pr.pop("inventory_value", None)

    return json_ok({"ok": True, **result}, user)


@panel_bp.route("/api/categories/decide", methods=["POST"])
@auth_required("panel_maestro")
def decide_category_change():
    """Confirma, aprueba (Dirección en TOP/EXMAE), rechaza o fija manualmente la categoría de un producto."""
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}

    raw_pid = data.get("product_id")
    if raw_pid in (None, "") or isinstance(raw_pid, bool):
        raise ValidationSecurityError("Falta `product_id` para decidir categoría.")
    try:
        pid = int(raw_pid)
    except (TypeError, ValueError):
        raise ValidationSecurityError("`product_id` inválido.")

    action = (data.get("action") or "confirm").strip().lower()
    raw_as_of = (data.get("as_of") or "").strip()
    as_of_dt = None
    if raw_as_of:
        as_of_dt = parse_date(raw_as_of)
        if as_of_dt is None:
            raise ValidationSecurityError("`as_of` debe tener formato YYYY-MM-DD.")

    result = apply_category_decision(
        conn,
        product_id=pid,
        action=action,
        user=user,
        password=data.get("password"),
        reason=data.get("reason") or "",
        new_category=data.get("new_category"),
        review_date=data.get("review_date"),
        base_product_id=data.get("base_product_id"),
        change_source=data.get("change_source") or "manual_panel",
        as_of=as_of_dt,
    )
    conn.commit()
    if result.get("applied"):
        recompute_products_incremental(
            conn,
            {pid},
            schedule_full_bg=not current_app.config.get("TESTING", False),
        )
    invalidate_caches()
    return json_ok(result, user)


@panel_bp.route("/api/categories/import-initial", methods=["POST"])
@auth_required("configuracion")
def import_initial_categories():
    """Carga un archivo Excel `.xlsx` de catálogo categorizado SIEMPRE como `proposed_category` (DOC 4 Sec. 5.10)."""
    conn = get_db()
    user = g.current_user
    _require_category_management_authority(conn, user)

    upload = request.files.get("file")
    if not upload:
        raise ValidationSecurityError("Selecciona un archivo Excel (.xlsx).")
    fname = (upload.filename or "").strip().lower()
    if fname and not fname.endswith(".xlsx"):
        raise ValidationSecurityError("Solo se aceptan archivos Excel (.xlsx).")
    file_bytes = upload.read(MAX_CATEGORY_XLSX_BYTES + 1)
    if not file_bytes:
        raise ValidationSecurityError("El archivo Excel está vacío.")
    if len(file_bytes) > MAX_CATEGORY_XLSX_BYTES:
        raise ValidationSecurityError("El archivo Excel supera el límite de 10 MB.")

    raw_dry = request.form.get("dry_run")
    if raw_dry is None:
        raw_dry = request.args.get("dry_run", "0")
    dry_run = str(raw_dry).strip().lower() in ("1", "true", "si", "sí", "yes")

    result = import_initial_categories_xlsx(conn, file_bytes, dry_run=dry_run)
    if not dry_run:
        record_audit(
            conn,
            user=user,
            entity_type="category_import",
            field_name="import_initial_xlsx",
            old_value="",
            new_value=f"matched={result['matched']},applied_proposals={result['applied_proposals']},missing_as_new={result['missing_from_excel_as_new']}",
            reason=(request.form.get("reason") or "Carga inicial de categorías propuestas desde Excel").strip()[:280],
        )
        conn.commit()
        invalidate_caches()

    return json_ok(result, user)


@panel_bp.route("/api/categories/<int:product_id>/history", methods=["GET"])
@auth_required("panel_maestro")
def get_category_history_route(product_id: int):
    """Devuelve el estado actual de categoría DOC 4 y su bitácora inalterable (`product_category_history`)."""
    conn = get_db()
    user = g.current_user
    prod = conn.execute(
        """
        SELECT id, sku, name, category, status, is_top_manual,
               creata_category, proposed_category, proposed_category_reason,
               proposed_category_status, category_pinned, category_pin_reason,
               category_review_date, base_product_id, category_last_changed_at
        FROM products
        WHERE id = ?
        """,
        (product_id,),
    ).fetchone()
    if not prod:
        return json_ok({"error": "Producto no encontrado.", "code": "not_found"}, user, status=404)

    try:
        limit = int(request.args.get("limit", "50") or 50)
    except ValueError:
        limit = 50

    d = dict(prod)
    ccat = resolve_product_category(d)
    history = get_product_category_history(conn, product_id, limit=limit)
    return json_ok(
        {
            "ok": True,
            "product_id": int(d["id"]),
            "sku": d["sku"],
            "name": d["name"],
            "creata_category": ccat,
            "creata_category_label": CREATA_CATEGORY_LABELS.get(ccat, ccat),
            "proposed_category": d.get("proposed_category"),
            "proposed_category_reason": d.get("proposed_category_reason") or "",
            "proposed_category_status": d.get("proposed_category_status") or "",
            "category_pinned": bool(d.get("category_pinned")),
            "category_pin_reason": d.get("category_pin_reason") or "",
            "category_review_date": d.get("category_review_date"),
            "base_product_id": d.get("base_product_id"),
            "category_last_changed_at": d.get("category_last_changed_at"),
            "history": history,
        },
        user,
    )

