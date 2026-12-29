"""Rutas REST del 8.º espacio: Análisis de inventario (Complemento 15 dic / Complemento 2 — Secciones 1 a 14).

Opera 100% de forma local en SQLite (sin conexión ni escritura en Odoo; integración con Odoo pendiente).
Todas las mutaciones relevantes quedan registradas en `audit_log` y las acciones protegidas exigen
contraseña personal y motivo obligatorio.
"""

from __future__ import annotations

import base64
import html
import io
import json
import os
import sqlite3
import uuid
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import openpyxl
from flask import Blueprint, Response, current_app, g, request
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from PIL import Image as PILImage

from db import now_iso, parse_param_value, rows_to_dicts, set_param_value, today_iso
from engines import (
    ensure_engine_parameters,
    get_as_of_date,
    load_param_resolver,
)
from engines.discount_engine import (
    DiscountOverrideRequired,
    migrate_discounts_to_multiples_of_5,
    validate_discount_assignment,
)
from engines.doc5_redistribution_engine import (
    compute_doc5_discount_suggestions,
    compute_doc5_full_bundle,
    compute_doc5_redistribution_plan,
    compute_protected_display_and_kit,
    compute_quarterly_threshold_validation,
    load_doc5_context,
)
from engines.inventory_analysis_engine import (
    INSPECTION_CHECKLIST_KEYS,
    compute_inventory_analysis,
    ensure_periodic_cut_if_due,
    save_inventory_analysis_cut,
)
from routes import (
    auth_required,
    cached_json_ok,
    get_db,
    invalidate_caches,
    json_ok,
    trigger_recompute,
)
from security import (
    PermissionDeniedError,
    ValidationSecurityError,
    authorize_action,
    check_store_scope,
    get_field_access_for_user,
    has_action_permission,
    record_audit,
    validate_reason,
)
from services.excel_service import (
    export_doc5_discounts_to_excel,
    export_doc5_redistribution_plan_to_excel,
)

inventory_analysis_bp = Blueprint("inventory_analysis_api", __name__)

STORE_MANAGER_ALLOW_KEYS = ("comparative_store_sales", "movement_explanation")

ALLOWED_EDITABLE_PARAM_KEYS = frozenset({
    "store_warehouse_reliable_by_store",
    "inv_analysis_slow_vigilar_days",
    "inv_analysis_slow_remate_days",
    "inv_analysis_slow_200_days",
    "inv_analysis_new_store_days",
    "inv_analysis_new_store_ref_months",
    "inv_analysis_new_store_ref_ratio",
    "inv_analysis_prueba_min_days",
    "inv_analysis_move_min_sales_12m",
    "inv_analysis_return_cedis_min_sales_12m",
    "inv_analysis_return_same_store_cooldown_days",
    "inv_analysis_return_unexhibited_cooldown_days",
    "inv_analysis_recent_arrival_days",
    "inv_analysis_rotates_no_display_cov_months",
    "inv_analysis_incoherent_po_cov_months",
    "inv_analysis_no_discount_min_sales_12m",
    "inv_analysis_no_discount_max_cov_months",
    "inv_analysis_cov_disc_30_months",
    "inv_analysis_cov_disc_35_months",
    "inv_analysis_cov_disc_40_months",
    "inv_analysis_min_price_cost_ratio",
    "inv_analysis_winners_top_n",
    "inv_analysis_max_discount_pct",
    "inv_analysis_discount_multiple",
    "doc5_new_product_days",
    "doc5_slow_days_accessories",
    "doc5_slow_disc_accessories_step1",
    "doc5_slow_disc_accessories_step2",
    "doc5_slow_days_accessories_step2",
    "doc5_slow_days_decor",
    "doc5_slow_disc_decor_step1",
    "doc5_slow_days_furniture",
    "doc5_slow_disc_furniture_step1",
    "doc5_cycle_wait_days",
    "doc5_cycle_step_pp",
    "doc5_cycle_step_days",
    "doc5_cycle_max_pct",
    "doc5_outlet_wait_days_at_max",
    "doc5_liquidation_pct",
    "doc5_global_cap_pct",
    "doc5_exmae_cov_cap_pct",
    "doc5_cov_tier1_months",
    "doc5_cov_tier2_months",
    "doc5_cov_tier3_months",
    "doc5_cov_tier1_pct",
    "doc5_cov_tier2_pct",
    "doc5_cov_tier3_pct",
    "doc5_top_excess_cov_months",
    "doc5_move_min_other_store_units_12m",
    "doc5_return_cedis_min_annual_units",
    "doc5_incoherent_po_months",
    "doc5_casa_creata_ref_share",
    "doc5_kit_sabanas",
    "doc5_kit_duvet_funda",
    "doc5_kit_relleno_duvet",
    "doc5_kit_cubrecama",
    "doc5_kit_almohada",
    "doc5_kit_funda_almohada",
    "doc5_fixed_display_categories",
    "doc5_model_sample_enabled",
    "doc5_min_exhibition_piece_enabled",
})

PIL_FORMAT_TO_MIME = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "WEBP": "image/webp",
}
ALLOWED_MOVEMENTS = frozenset({
    "Entra de CEDIS",
    "Llega de otra tienda",
    "Regresa a CEDIS",
    "Completa set en otra tienda",
    "Sale",
    "Remate en la tienda",
    "Vigilar",
})
MAX_PHOTO_BYTES = 8 * 1024 * 1024
MAX_PHOTOS_PER_REQUEST = 20


def _photos_dir() -> Path:
    db_path = current_app.config.get("DB_PATH")
    base = Path(db_path).resolve().parent if db_path else Path(__file__).resolve().parent.parent / "data"
    pdir = base / "inspection_photos"
    pdir.mkdir(parents=True, exist_ok=True)
    return pdir


def _parse_int_arg(raw: Any) -> Optional[int]:
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _parse_bool_arg(raw: Any) -> bool:
    return str(raw or "").strip().lower() in ("1", "true", "yes", "si", "sí")


def _ensure_location(
    conn: sqlite3.Connection,
    location_type: str,
    *,
    store_id: Optional[int] = None,
    code_fallback: str = "CEDIS_REVISION",
    name_fallback: str = "CEDIS — Revisión de regreso",
    is_sellable: int = 0,
) -> int:
    if store_id is not None:
        row = conn.execute(
            "SELECT id FROM locations WHERE location_type = ? AND store_id = ? LIMIT 1",
            (location_type, int(store_id)),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT id FROM locations WHERE location_type = ? LIMIT 1",
            (location_type,),
        ).fetchone()
    if row:
        return int(row["id"])
    cur = conn.execute(
        """
        INSERT INTO locations (code, name, location_type, store_id, is_sellable, active)
        VALUES (?, ?, ?, ?, ?, 1)
        """,
        (code_fallback, name_fallback, location_type, store_id, int(is_sellable)),
    )
    return int(cur.lastrowid)


def _adjust_balance(
    conn: sqlite3.Connection,
    product_id: int,
    location_id: int,
    delta_qty: float,
    now: str,
    *,
    enforce_available: bool = True,
) -> float:
    row = conn.execute(
        "SELECT id, qty_physical, qty_reserved FROM inventory_balances WHERE product_id = ? AND location_id = ?",
        (int(product_id), int(location_id)),
    ).fetchone()
    if float(delta_qty) < 0:
        need = abs(float(delta_qty))
        phys = float(row["qty_physical"] or 0.0) if row else 0.0
        resv = float(row["qty_reserved"] or 0.0) if row else 0.0
        avail = max(0.0, phys - resv)
        if enforce_available and avail + 1e-9 < need:
            raise ValidationSecurityError(
                f"Existencia disponible insuficiente en la ubicación origen (disponible: {int(avail)}, solicitado: {int(need)})."
            )
        new_qty = max(resv if enforce_available else 0.0, phys - need)
        conn.execute(
            "UPDATE inventory_balances SET qty_physical = ?, updated_at = ? WHERE id = ?",
            (new_qty, now, int(row["id"])),
        )
        return new_qty
    if row:
        new_qty = float(row["qty_physical"] or 0.0) + float(delta_qty)
        conn.execute(
            "UPDATE inventory_balances SET qty_physical = ?, updated_at = ? WHERE id = ?",
            (new_qty, now, int(row["id"])),
        )
        return new_qty
    new_qty = max(0.0, float(delta_qty))
    conn.execute(
        """
        INSERT INTO inventory_balances (product_id, location_id, qty_physical, qty_reserved, updated_at)
        VALUES (?, ?, ?, 0.0, ?)
        """,
        (int(product_id), int(location_id), new_qty, now),
    )
    return new_qty


def _deduct_from_store_locations(
    conn: sqlite3.Connection,
    product_id: int,
    store_id: int,
    qty: int,
    now: str,
) -> int:
    """Descuenta localmente `qty` de existencias disponibles (sin tocar apartados) en tienda (piso -> bodega)."""
    locs = conn.execute(
        """
        SELECT l.id, l.location_type, COALESCE(ib.qty_physical, 0) AS qty_physical, COALESCE(ib.qty_reserved, 0) AS qty_reserved
        FROM locations l
        LEFT JOIN inventory_balances ib ON ib.location_id = l.id AND ib.product_id = ?
        WHERE l.store_id = ? AND l.location_type IN ('store_floor', 'store_warehouse')
        ORDER BY CASE l.location_type WHEN 'store_floor' THEN 0 ELSE 1 END, l.id
        """,
        (int(product_id), int(store_id)),
    ).fetchall()
    total_avail = sum(max(0.0, float(lr["qty_physical"] or 0.0) - float(lr["qty_reserved"] or 0.0)) for lr in locs)
    if total_avail + 1e-9 < float(qty):
        raise ValidationSecurityError(
            f"No hay suficiente existencia disponible en tienda (disponible: {int(total_avail)}, solicitado: {int(qty)})."
        )
    remaining = float(qty)
    primary_loc_id: Optional[int] = None
    for lr in locs:
        if primary_loc_id is None:
            primary_loc_id = int(lr["id"])
        avail = max(0.0, float(lr["qty_physical"] or 0.0) - float(lr["qty_reserved"] or 0.0))
        take = min(remaining, avail)
        if take > 0:
            _adjust_balance(conn, product_id, int(lr["id"]), -take, now, enforce_available=True)
            remaining -= take
        if remaining <= 0:
            break
    return primary_loc_id or _ensure_location(
        conn, "store_floor", store_id=store_id, code_fallback=f"STORE_{store_id}_FLOOR", name_fallback=f"Tienda {store_id} Piso", is_sellable=1
    )


def _list_pending_cedis_inspections(
    conn: sqlite3.Connection,
    *,
    store_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    sql = """
        SELECT ri.*, p.sku, p.name AS product_name, p.category, s.name AS store_name, s.code AS store_code
        FROM return_inspections ri
        JOIN products p ON p.id = ri.product_id
        JOIN stores s ON s.id = ri.origin_store_id
        WHERE ri.stage = 'tienda' AND ri.verdict = 'pendiente'
    """
    params: List[Any] = []
    if store_id is not None:
        sql += " AND ri.origin_store_id = ?"
        params.append(int(store_id))
    sql += " ORDER BY ri.inspected_at DESC, ri.id DESC"
    rows = rows_to_dicts(conn.execute(sql, params).fetchall())
    if not rows:
        return []
    insp_ids = [int(r["id"]) for r in rows]
    placeholders = ",".join("?" for _ in insp_ids)
    photos = rows_to_dicts(
        conn.execute(
            f"SELECT * FROM return_inspection_photos WHERE inspection_id IN ({placeholders}) ORDER BY id",
            insp_ids,
        ).fetchall()
    )
    photos_by_insp: Dict[int, List[Dict[str, Any]]] = {}
    for ph in photos:
        photos_by_insp.setdefault(int(ph["inspection_id"]), []).append({
            "id": int(ph["id"]),
            "filename": ph["filename"],
            "mime_type": ph["mime_type"],
            "size_bytes": int(ph["size_bytes"] or 0),
            "url": f"/api/inventory-analysis/returns/photos/{int(ph['id'])}",
            "uploaded_by": ph["uploaded_by"],
            "uploaded_at": ph["uploaded_at"],
        })
    for r in rows:
        try:
            r["checklist"] = json.loads(r.get("checklist_json") or "{}")
        except Exception:
            r["checklist"] = {}
        r["photos"] = photos_by_insp.get(int(r["id"]), [])
    return rows


def _list_recent_exchanges(
    conn: sqlite3.Connection,
    *,
    store_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    sql = """
        SELECT er.*, s.name AS store_name, s.code AS store_code
        FROM exchange_requests er
        JOIN stores s ON s.id = er.store_id
        WHERE er.status IN ('enviada', 'aprobada', 'programada', 'en_revision', 'realizada')
    """
    params: List[Any] = []
    if store_id is not None:
        sql += " AND er.store_id = ?"
        params.append(int(store_id))
    sql += " ORDER BY er.id DESC LIMIT 25"
    reqs = rows_to_dicts(conn.execute(sql, params).fetchall())
    if not reqs:
        return []
    req_ids = [int(r["id"]) for r in reqs]
    ph = ",".join("?" for _ in req_ids)
    lines = rows_to_dicts(
        conn.execute(
            f"""
            SELECT erl.*, p.sku, p.name AS product_name,
                   lf.name AS from_location_name, lt.name AS to_location_name
            FROM exchange_request_lines erl
            JOIN products p ON p.id = erl.product_id
            LEFT JOIN locations lf ON lf.id = erl.from_location_id
            LEFT JOIN locations lt ON lt.id = erl.to_location_id
            WHERE erl.request_id IN ({ph})
            ORDER BY erl.id
            """,
            req_ids,
        ).fetchall()
    )
    by_req: Dict[int, List[Dict[str, Any]]] = {}
    for ln in lines:
        by_req.setdefault(int(ln["request_id"]), []).append(ln)
    for r in reqs:
        r["lines"] = by_req.get(int(r["id"]), [])
    return reqs


def _build_permissions_map(conn: sqlite3.Connection, user: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "role": user["role"],
        "store_id": user.get("store_id"),
        "can_confirm_params": has_action_permission(conn, user, "inventory_analysis_approve"),
        "can_rotation_cut": has_action_permission(conn, user, "inventory_analysis_rotation_cut"),
        "can_save_cut": has_action_permission(conn, user, "inventory_analysis_convert"),
        "can_convert_actions": has_action_permission(conn, user, "inventory_analysis_convert"),
        "can_accept_store": has_action_permission(conn, user, "inventory_analysis_store_accept"),
        "can_po_action": has_action_permission(conn, user, "inventory_analysis_po_action"),
        "can_po_bet": has_action_permission(conn, user, "inventory_analysis_po_bet"),
        "can_inspect_store": has_action_permission(conn, user, "inventory_analysis_inspect_store"),
        "can_inspect_cedis": has_action_permission(conn, user, "inventory_analysis_inspect_cedis"),
        "can_migrate_discounts": has_action_permission(conn, user, "inventory_analysis_approve"),
        "can_cancel_po": has_action_permission(conn, user, "inventory_analysis_approve"),
    }


def _scope_analysis_for_role(
    conn: sqlite3.Connection,
    user: Dict[str, Any],
    result: Dict[str, Any],
) -> Tuple[Dict[str, Any], Optional[Tuple[str, ...]]]:
    role = user["role"]
    perms = _build_permissions_map(conn, user)

    saved_cuts = rows_to_dicts(
        conn.execute(
            """
            SELECT id, cut_date, cut_type, is_rotation_cut, created_by, created_at
            FROM inventory_analysis_cuts
            ORDER BY cut_date DESC, id DESC
            LIMIT 30
            """
        ).fetchall()
    )
    active_bets = rows_to_dicts(
        conn.execute(
            """
            SELECT b.*, p.sku, p.name AS product_name, po.po_number
            FROM purchase_order_bets b
            JOIN products p ON p.id = b.product_id
            LEFT JOIN purchase_orders po ON po.id = b.po_id
            WHERE b.active = 1
            ORDER BY b.review_date ASC, b.id DESC
            """
        ).fetchall()
    )

    if role == "gerente_tienda":
        sid = user.get("store_id")
        sid_str = str(int(sid)) if sid is not None else ""
        own_rows = (result.get("store_views") or {}).get(sid_str, [])
        own_store = [s for s in (result.get("stores") or []) if int(s["id"]) == int(sid)] if sid is not None else []
        payload = {
            "cut_date": result["cut_date"],
            "is_rotation_cut": result["is_rotation_cut"],
            "is_preview": result["is_preview"],
            "odoo_sync_pending": True,
            "role_view": "gerente_tienda",
            "stores": own_store,
            "filter_options": {
                "stores": own_store,
                "categories": result["filter_options"]["categories"],
                "suppliers": [],
            },
            "store_views": {sid_str: own_rows} if sid_str else {},
            "pending_cedis_inspections": _list_pending_cedis_inspections(conn, store_id=sid),
            "recent_exchanges": _list_recent_exchanges(conn, store_id=sid),
            "checklist_schema": result["checklist_schema"],
            "permissions": perms,
        }
        return payload, STORE_MANAGER_ALLOW_KEYS

    if role == "compras":
        blocks = result.get("blocks") or {}
        payload = {
            **result,
            "role_view": "compras",
            "blocks": {
                "where_is_inventory": {
                    "locations": blocks.get("where_is_inventory", {}).get("locations", []),
                    "total_pieces": blocks.get("where_is_inventory", {}).get("total_pieces", 0),
                    "total_cost": blocks.get("where_is_inventory", {}).get("total_cost", 0.0),
                    "in_cedis_revision_pieces": blocks.get("where_is_inventory", {}).get("in_cedis_revision_pieces", 0),
                    "out_of_analysis_count": blocks.get("where_is_inventory", {}).get("out_of_analysis_count", 0),
                    "out_of_analysis_cost": blocks.get("where_is_inventory", {}).get("out_of_analysis_cost", 0.0),
                    "out_of_analysis": [],
                },
                "unexhibited_warehouse": blocks.get("unexhibited_warehouse", {}),
                "incoherent_orders": blocks.get("incoherent_orders", {}),
            },
            "store_views": {},
            "saved_cuts": saved_cuts,
            "active_po_bets": active_bets,
            "pending_cedis_inspections": [],
            "recent_exchanges": [],
            "permissions": perms,
        }
        return payload, None

    if role == "almacen":
        blocks = result.get("blocks") or {}
        payload = {
            **result,
            "role_view": "almacen",
            "blocks": {
                "where_is_inventory": blocks.get("where_is_inventory", {}),
                "slow_in_stores": blocks.get("slow_in_stores", {}),
                "unexhibited_warehouse": blocks.get("unexhibited_warehouse", {}),
            },
            "saved_cuts": saved_cuts,
            "active_po_bets": [],
            "pending_cedis_inspections": _list_pending_cedis_inspections(conn),
            "recent_exchanges": _list_recent_exchanges(conn),
            "permissions": perms,
        }
        return payload, None

    payload = {
        **result,
        "role_view": role,
        "saved_cuts": saved_cuts,
        "active_po_bets": active_bets,
        "pending_cedis_inspections": _list_pending_cedis_inspections(conn),
        "recent_exchanges": _list_recent_exchanges(conn),
        "permissions": perms,
    }
    return payload, None


# ===========================================================================
# 1. CONSULTA PRINCIPAL, VISTA PREVIA EN VIVO Y CONFIRMACIÓN DE PARÁMETROS
# ===========================================================================

@inventory_analysis_bp.route("/api/inventory-analysis", methods=["GET"])
@auth_required("analisis_inventario")
def get_inventory_analysis():
    conn = get_db()
    user = g.current_user

    if _parse_bool_arg(request.args.get("auto_periodic", "1")):
        try:
            ensure_periodic_cut_if_due(conn)
        except Exception:
            pass

    store_filter = _parse_int_arg(request.args.get("store_id"))
    if user["role"] == "gerente_tienda":
        if store_filter is not None and user.get("store_id") is not None and int(store_filter) != int(user["store_id"]):
            raise PermissionDeniedError("Solo puedes consultar el análisis de tu propia tienda.")
        store_filter = user.get("store_id")

    category_filter = (request.args.get("category") or "").strip() or None
    supplier_filter = _parse_int_arg(request.args.get("supplier_id"))
    is_rotation_cut = _parse_bool_arg(request.args.get("rotation_cut"))
    if is_rotation_cut and not has_action_permission(conn, user, "inventory_analysis_rotation_cut"):
        raise PermissionDeniedError("Solo Dirección puede previsualizar un corte de rotación sin piso de margen.")

    allow_keys = STORE_MANAGER_ALLOW_KEYS if user["role"] == "gerente_tienda" else None

    def _build():
        result = compute_inventory_analysis(
            conn,
            store_filter=store_filter,
            category_filter=category_filter,
            supplier_filter=supplier_filter,
            is_rotation_cut=is_rotation_cut,
        )
        payload, _ = _scope_analysis_for_role(conn, user, result)
        return payload

    return cached_json_ok(
        "inventory_analysis_main",
        _build,
        user,
        conn=conn,
        extra_stamp=(store_filter, category_filter, supplier_filter, is_rotation_cut),
        allow_keys=allow_keys,
    )


@inventory_analysis_bp.route("/api/inventory-analysis/preview", methods=["POST"])
@auth_required("analisis_inventario")
def preview_inventory_analysis():
    conn = get_db()
    user = g.current_user
    body = request.get_json(silent=True) or {}
    overrides_raw = body.get("param_overrides") or {}
    if not isinstance(overrides_raw, dict):
        raise ValidationSecurityError("param_overrides debe ser un objeto JSON.")
    overrides = {k: v for k, v in overrides_raw.items() if k in ALLOWED_EDITABLE_PARAM_KEYS}

    store_filter = _parse_int_arg(body.get("store_id"))
    if user["role"] == "gerente_tienda":
        store_filter = user.get("store_id")
    category_filter = (body.get("category") or "").strip() or None
    supplier_filter = _parse_int_arg(body.get("supplier_id"))
    is_rotation_cut = bool(body.get("is_rotation_cut"))
    if is_rotation_cut and not has_action_permission(conn, user, "inventory_analysis_rotation_cut"):
        raise PermissionDeniedError("Solo Dirección puede simular un corte de rotación sin piso de margen.")

    result = compute_inventory_analysis(
        conn,
        param_overrides=overrides,
        store_filter=store_filter,
        category_filter=category_filter,
        supplier_filter=supplier_filter,
        is_rotation_cut=is_rotation_cut,
    )
    payload, allow_keys = _scope_analysis_for_role(conn, user, result)
    payload["is_preview"] = True
    payload["applied_overrides"] = overrides
    return json_ok(payload, user, allow_keys=allow_keys)


@inventory_analysis_bp.route("/api/inventory-analysis/confirm-params", methods=["POST"])
@auth_required("analisis_inventario")
def confirm_inventory_analysis_params():
    conn = get_db()
    user = g.current_user
    body = request.get_json(silent=True) or {}
    overrides_raw = body.get("param_overrides") or {}
    if not isinstance(overrides_raw, dict) or not overrides_raw:
        raise ValidationSecurityError("Debes indicar al menos un parámetro para confirmar.")

    password = body.get("password") or ""
    reason = body.get("reason") or ""
    auth = authorize_action(
        conn,
        user,
        "inventory_analysis_approve",
        password=password,
        reason=reason,
    )
    ensure_engine_parameters(conn)

    updated: List[Dict[str, Any]] = []
    for key, new_val in overrides_raw.items():
        if key not in ALLOWED_EDITABLE_PARAM_KEYS:
            raise ValidationSecurityError(f"El parámetro '{key}' no está permitido desde Análisis de inventario.")
        old_row = conn.execute(
            "SELECT value_text, value_type FROM parameters WHERE param_key = ? AND scope_type = 'global' AND scope_value = '*'",
            (key,),
        ).fetchone()
        old_val = parse_param_value(old_row["value_text"], old_row["value_type"]) if old_row else None
        if key == "store_warehouse_reliable_by_store":
            if isinstance(new_val, dict):
                val_to_store = {str(k).upper(): bool(v) for k, v in new_val.items()}
            elif isinstance(new_val, str):
                parsed = json.loads(new_val)
                val_to_store = {str(k).upper(): bool(v) for k, v in parsed.items()}
            else:
                raise ValidationSecurityError("store_warehouse_reliable_by_store debe ser un objeto por tienda.")
            set_param_value(conn, key, val_to_store, updated_by=user["username"])
            stored_repr = json.dumps(val_to_store, ensure_ascii=False)
        else:
            set_param_value(conn, key, new_val, updated_by=user["username"])
            stored_repr = str(new_val)

        record_audit(
            conn,
            entity_type="parameter",
            field_name=key,
            old_value=json.dumps(old_val, ensure_ascii=False) if isinstance(old_val, dict) else old_val,
            new_value=stored_repr,
            user=user,
            reason=auth["reason"],
            on_behalf_of=auth["on_behalf_of"],
        )
        updated.append({"param_key": key, "old_value": old_val, "new_value": new_val})

    conn.commit()
    trigger_recompute(conn)
    return json_ok({"updated": updated, "count": len(updated)}, user)


# ===========================================================================
# 2. CORTES GUARDADOS INMUTABLES Y SEGUIMIENTO
# ===========================================================================

@inventory_analysis_bp.route("/api/inventory-analysis/cuts", methods=["POST"])
@auth_required("analisis_inventario")
def create_inventory_analysis_cut():
    conn = get_db()
    user = g.current_user
    body = request.get_json(silent=True) or {}
    cut_type = str(body.get("cut_type") or "manual").strip().lower()
    if cut_type not in ("quincenal", "mensual", "manual"):
        cut_type = "manual"
    is_rotation_cut = bool(body.get("is_rotation_cut"))
    password = body.get("password") or ""
    reason = body.get("reason") or ""

    if is_rotation_cut:
        auth = authorize_action(
            conn,
            user,
            "inventory_analysis_rotation_cut",
            password=password,
            reason=reason,
        )
    else:
        auth = authorize_action(
            conn,
            user,
            "inventory_analysis_convert",
            password=password,
            reason=reason or f"Guardar corte {cut_type}",
        )

    result = compute_inventory_analysis(conn, is_rotation_cut=is_rotation_cut)
    saved = save_inventory_analysis_cut(
        conn,
        result,
        cut_type=cut_type,
        created_by=user["username"],
        on_behalf_of=auth.get("on_behalf_of"),
    )
    record_audit(
        conn,
        entity_type="inventory_analysis_cut",
        entity_id=saved["cut_id"],
        field_name="cut_created",
        old_value=None,
        new_value=f"{cut_type}|rotation={int(is_rotation_cut)}|items={saved['items_saved']}",
        user=user,
        reason=auth.get("reason") or f"Corte {cut_type} guardado",
        on_behalf_of=auth.get("on_behalf_of"),
    )
    conn.commit()
    invalidate_caches()
    return json_ok({"cut": saved, "is_rotation_cut": is_rotation_cut}, user, status=201)


@inventory_analysis_bp.route("/api/inventory-analysis/cuts/<int:cut_id>", methods=["GET"])
@auth_required("analisis_inventario")
def get_inventory_analysis_cut(cut_id: int):
    conn = get_db()
    user = g.current_user
    row = conn.execute("SELECT * FROM inventory_analysis_cuts WHERE id = ?", (int(cut_id),)).fetchone()
    if not row:
        raise ValidationSecurityError("El corte solicitado no existe.")
    cut = dict(row)
    items_sql = """
        SELECT ci.*, p.sku, p.name AS product_name, s.name AS store_name, ts.name AS target_store_name
        FROM inventory_analysis_cut_items ci
        LEFT JOIN products p ON p.id = ci.product_id
        LEFT JOIN stores s ON s.id = ci.store_id
        LEFT JOIN stores ts ON ts.id = ci.target_store_id
        WHERE ci.cut_id = ?
    """
    params: List[Any] = [int(cut_id)]
    allow_keys = None
    if user["role"] == "gerente_tienda":
        items_sql += " AND ci.store_id = ?"
        params.append(int(user["store_id"]))
        allow_keys = STORE_MANAGER_ALLOW_KEYS
    items_sql += " ORDER BY ci.id"
    items = rows_to_dicts(conn.execute(items_sql, params).fetchall())
    payload = {
        "id": int(cut["id"]),
        "cut_date": cut["cut_date"],
        "cut_type": cut["cut_type"],
        "is_rotation_cut": bool(cut["is_rotation_cut"]),
        "created_by": cut["created_by"],
        "on_behalf_of": cut["on_behalf_of"],
        "created_at": cut["created_at"],
        "params": json.loads(cut.get("params_json") or "{}"),
        "header": {} if user["role"] == "gerente_tienda" else json.loads(cut.get("header_json") or "{}"),
        "summary": {} if user["role"] == "gerente_tienda" else json.loads(cut.get("summary_json") or "{}"),
        "summary_text": "" if user["role"] == "gerente_tienda" else (cut.get("summary_text") or ""),
        "items": items,
    }
    return json_ok(payload, user, allow_keys=allow_keys)


@inventory_analysis_bp.route("/api/inventory-analysis/cut-items/<int:item_id>/status", methods=["POST"])
@auth_required("analisis_inventario")
def update_cut_item_status(item_id: int):
    conn = get_db()
    user = g.current_user
    row = conn.execute("SELECT * FROM inventory_analysis_cut_items WHERE id = ?", (int(item_id),)).fetchone()
    if not row:
        raise ValidationSecurityError("La sugerencia del corte no existe.")
    item = dict(row)
    body = request.get_json(silent=True) or {}
    new_status = str(body.get("status") or "").strip().lower()
    if new_status not in ("pendiente", "aceptada", "rechazada", "ejecutada"):
        raise ValidationSecurityError("Estado inválido. Usa: pendiente, aceptada, rechazada o ejecutada.")
    if user["role"] == "gerente_tienda":
        check_store_scope(user, item.get("store_id"))
        authorize_action(conn, user, "inventory_analysis_store_accept")
        if new_status == "ejecutada":
            raise PermissionDeniedError("Solo Comercial, Almacén o Dirección pueden marcar una sugerencia como ejecutada.")
    else:
        authorize_action(conn, user, "inventory_analysis_convert")
    reason = str(body.get("reason") or "").strip()
    if new_status == "rechazada":
        reason = validate_reason(reason)

    now = now_iso()
    executed_at = now if new_status == "ejecutada" else item.get("executed_at")
    conn.execute(
        """
        UPDATE inventory_analysis_cut_items
        SET status = ?, status_reason = ?, decided_by = ?, decided_at = ?, executed_at = ?
        WHERE id = ?
        """,
        (new_status, reason, user["username"], now, executed_at, int(item_id)),
    )
    record_audit(
        conn,
        product_id=item.get("product_id"),
        entity_type="inventory_analysis_cut_item",
        entity_id=int(item_id),
        field_name="status",
        old_value=item["status"],
        new_value=new_status,
        user=user,
        reason=reason or f"Cambio de estado a {new_status}",
    )
    conn.commit()
    invalidate_caches()
    return json_ok({"id": int(item_id), "status": new_status, "status_reason": reason}, user)


# ===========================================================================
# 3. ACCIONES LOCALES (SIN ODOO): MOVIMIENTOS DE TIENDA, DESCUENTOS Y ÓRDENES
# ===========================================================================

@inventory_analysis_bp.route("/api/inventory-analysis/actions/accept-store-movements", methods=["POST"])
@auth_required("analisis_inventario")
def accept_store_movements():
    conn = get_db()
    user = g.current_user
    body = request.get_json(silent=True) or {}
    store_id = _parse_int_arg(body.get("store_id"))
    if store_id is None:
        raise ValidationSecurityError("Debes indicar la tienda (store_id).")
    check_store_scope(user, store_id)
    authorize_action(conn, user, "inventory_analysis_store_accept")

    items = body.get("items") or []
    if not isinstance(items, list) or not items:
        raise ValidationSecurityError("Selecciona al menos un movimiento de la tienda para aceptar.")

    cut_id = _parse_int_arg(body.get("cut_id"))
    reason = str(body.get("reason") or "Aceptado desde Análisis de inventario (operación local)").strip()
    now = now_iso()
    as_of_str = get_as_of_date(conn).isoformat()

    cedis_loc_id = _ensure_location(conn, "cedis", code_fallback="CEDIS", name_fallback="CEDIS", is_sellable=1)
    cedis_rev_id = _ensure_location(
        conn, "cedis_revision", code_fallback="CEDIS_REVISION", name_fallback="CEDIS — Revisión de regreso", is_sellable=0
    )
    outlet_loc_id = _ensure_location(conn, "outlet", code_fallback="OUTLET", name_fallback="Outlet Colosio", is_sellable=1)
    origin_floor_id = _ensure_location(
        conn, "store_floor", store_id=store_id, code_fallback=f"STORE_{store_id}_FLOOR", name_fallback=f"Tienda {store_id} Piso", is_sellable=1
    )

    cur = conn.execute(
        """
        INSERT INTO exchange_requests (
            store_id, cut_date, cut_id, status, created_by, reason, odoo_transfer_ref, created_at, updated_at
        ) VALUES (?, ?, ?, 'enviada', ?, ?, NULL, ?, ?)
        """,
        (int(store_id), as_of_str, cut_id, user["username"], reason, now, now),
    )
    req_id = int(cur.lastrowid)

    created_lines = 0
    for it in items:
        pid = _parse_int_arg(it.get("product_id"))
        if pid is None:
            continue
        mv = str(it.get("movement") or "").strip()
        if mv not in ALLOWED_MOVEMENTS:
            conn.rollback()
            raise ValidationSecurityError(f"Tipo de movimiento no permitido: '{mv}'.")
        mv_detail = str(it.get("movement_detail") or mv).strip()
        qty = max(1, int(it.get("pieces") or it.get("qty") or 1))
        target_sid = _parse_int_arg(it.get("target_store_id"))
        paired_pid = _parse_int_arg(it.get("paired_product_id"))
        skey = it.get("set_group_key")
        is_approx = 1 if it.get("is_approximate_set") else 0
        line_reason = str(it.get("movement_explanation") or it.get("reason") or mv_detail).strip()

        if mv == "Entra de CEDIS":
            direction = "entra"
            from_loc = cedis_loc_id
            to_loc = origin_floor_id
        elif mv == "Llega de otra tienda":
            orig_sid = _parse_int_arg(it.get("origin_store_id"))
            if orig_sid is None or int(orig_sid) == int(store_id):
                conn.rollback()
                raise ValidationSecurityError("El movimiento 'Llega de otra tienda' requiere una tienda origen válida distinta.")
            if user["role"] == "gerente_tienda":
                conn.rollback()
                raise PermissionDeniedError("Un gerente de tienda no puede solicitar extracciones desde otra tienda sin autorización central.")
            direction = "entra"
            from_loc = _ensure_location(
                conn, "store_floor", store_id=orig_sid, code_fallback=f"STORE_{orig_sid}_FLOOR", name_fallback=f"Tienda {orig_sid} Piso", is_sellable=1
            )
            to_loc = origin_floor_id
        elif mv == "Regresa a CEDIS":
            direction = "sale"
            from_loc = origin_floor_id
            to_loc = cedis_rev_id
        elif mv == "Completa set en otra tienda" or (mv == "Sale" and target_sid is not None):
            if target_sid is None or int(target_sid) == int(store_id):
                conn.rollback()
                raise ValidationSecurityError("Se requiere una tienda destino válida distinta a la origen.")
            direction = "sale"
            from_loc = origin_floor_id
            to_loc = _ensure_location(
                conn, "store_floor", store_id=target_sid, code_fallback=f"STORE_{target_sid}_FLOOR", name_fallback=f"Tienda {target_sid} Piso", is_sellable=1
            )
        elif mv in ("Sale", "Remate en la tienda") and "outlet" in mv_detail.lower():
            direction = "sale"
            from_loc = origin_floor_id
            to_loc = outlet_loc_id
        elif mv in ("Remate en la tienda", "Vigilar"):
            # No implica traslado físico entre ubicaciones
            continue
        else:
            # Cualquier otra salida de tienda hacia CEDIS debe pasar por CEDIS Revisión (Sec. 14)
            direction = "sale"
            from_loc = origin_floor_id
            to_loc = cedis_rev_id

        conn.execute(
            """
            INSERT INTO exchange_request_lines (
                request_id, direction, product_id, qty, from_location_id, to_location_id,
                paired_product_id, movement_kind, set_group_key, is_approximate_set, reason, line_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pendiente')
            """,
            (
                req_id,
                direction,
                int(pid),
                qty,
                from_loc,
                to_loc,
                paired_pid,
                mv,
                skey,
                is_approx,
                line_reason,
            ),
        )
        created_lines += 1

        if cut_id is not None:
            conn.execute(
                """
                UPDATE inventory_analysis_cut_items
                SET status = 'aceptada', decided_by = ?, decided_at = ?,
                    linked_entity_type = 'exchange_request', linked_entity_id = ?
                WHERE cut_id = ? AND store_id = ? AND product_id = ? AND status = 'pendiente'
                """,
                (user["username"], now, req_id, cut_id, int(store_id), int(pid)),
            )

    if created_lines == 0:
        conn.rollback()
        raise ValidationSecurityError("Ninguna fila válida para crear la solicitud de intercambio.")

    record_audit(
        conn,
        entity_type="exchange_request",
        entity_id=req_id,
        field_name="create_from_inventory_analysis",
        old_value=None,
        new_value=f"store={store_id}|lines={created_lines}|local_only=1",
        user=user,
        reason=reason,
    )
    conn.commit()
    invalidate_caches()
    return json_ok(
        {
            "exchange_request_id": req_id,
            "store_id": int(store_id),
            "lines_count": created_lines,
            "status": "enviada",
            "odoo_sync_pending": True,
        },
        user,
        status=201,
    )


@inventory_analysis_bp.route("/api/inventory-analysis/exchanges/<int:req_id>/complete", methods=["POST"])
@auth_required("analisis_inventario")
def complete_local_exchange(req_id: int):
    """Ejecuta localmente un traslado/intercambio aprobado moviendo `inventory_balances` sin Odoo."""
    conn = get_db()
    user = g.current_user
    if not (
        has_action_permission(conn, user, "inventory_analysis_convert")
        or has_action_permission(conn, user, "inventory_analysis_inspect_cedis")
    ):
        raise PermissionDeniedError("Solo Comercial, Almacén o Dirección pueden confirmar la ejecución local de un intercambio.")

    req_row = conn.execute("SELECT * FROM exchange_requests WHERE id = ?", (int(req_id),)).fetchone()
    if not req_row:
        raise ValidationSecurityError("La solicitud de intercambio no existe.")
    if req_row["status"] in ("realizada", "rechazada"):
        raise ValidationSecurityError(f"La solicitud #{req_id} ya se encuentra en estado '{req_row['status']}'.")

    lines = rows_to_dicts(
        conn.execute(
            """
            SELECT erl.*, lf.location_type AS from_loc_type, lt.location_type AS to_loc_type
            FROM exchange_request_lines erl
            LEFT JOIN locations lf ON lf.id = erl.from_location_id
            LEFT JOIN locations lt ON lt.id = erl.to_location_id
            WHERE erl.request_id = ?
            ORDER BY erl.id
            """,
            (int(req_id),),
        ).fetchall()
    )
    if not lines:
        raise ValidationSecurityError("La solicitud no tiene líneas.")

    # Regla Sec. 14: cualquier línea Tienda -> CEDIS / CEDIS_REVISION debe haber pasado revisión 2 momentos
    for ln in lines:
        if ln.get("line_status") == "realizada":
            continue
        is_store_to_cedis = (
            ln.get("movement_kind") == "Regresa a CEDIS"
            or (
                ln.get("from_loc_type") in ("store_floor", "store_warehouse")
                and ln.get("to_loc_type") in ("cedis", "cedis_revision")
            )
        )
        if is_store_to_cedis:
            raise ValidationSecurityError(
                "Los regresos de tienda a CEDIS deben completarse obligatoriamente mediante la revisión de salida (2+ fotos) y el dictamen de recepción en CEDIS."
            )

    now = now_iso()
    # Reclamo atómico de la solicitud para evitar ejecución concurrente duplicada
    claim = conn.execute(
        """
        UPDATE exchange_requests
        SET status = 'realizada', approved_by = COALESCE(approved_by, ?), updated_at = ?
        WHERE id = ? AND status IN ('enviada', 'aprobada', 'programada', 'en_revision')
        """,
        (user["username"], now, int(req_id)),
    )
    if claim.rowcount != 1:
        conn.rollback()
        raise ValidationSecurityError("La solicitud ya fue procesada por otra operación.")

    moved_lines = 0
    for ln in lines:
        if ln["line_status"] == "realizada":
            continue
        qty = max(1, int(ln["qty"] or 1))
        if ln.get("from_location_id"):
            _adjust_balance(conn, int(ln["product_id"]), int(ln["from_location_id"]), -qty, now, enforce_available=True)
        if ln.get("to_location_id"):
            _adjust_balance(conn, int(ln["product_id"]), int(ln["to_location_id"]), qty, now, enforce_available=True)
        conn.execute(
            "UPDATE exchange_request_lines SET line_status = 'realizada' WHERE id = ?",
            (int(ln["id"]),),
        )
        moved_lines += 1

    conn.execute(
        """
        UPDATE inventory_analysis_cut_items
        SET status = 'ejecutada', executed_at = ?
        WHERE linked_entity_type = 'exchange_request' AND linked_entity_id = ?
        """,
        (now, int(req_id)),
    )
    record_audit(
        conn,
        entity_type="exchange_request",
        entity_id=int(req_id),
        field_name="complete_local",
        old_value=req_row["status"],
        new_value="realizada",
        user=user,
        reason=f"Ejecución local confirmada ({moved_lines} líneas, sin Odoo)",
    )
    conn.commit()
    trigger_recompute(conn)
    return json_ok({"exchange_request_id": int(req_id), "status": "realizada", "moved_lines": moved_lines}, user)


@inventory_analysis_bp.route("/api/inventory-analysis/actions/add-to-discount-batch", methods=["POST"])
@auth_required("analisis_inventario")
def add_to_discount_batch():
    conn = get_db()
    user = g.current_user
    body = request.get_json(silent=True) or {}
    items = body.get("items") or []
    if not isinstance(items, list) or not items:
        raise ValidationSecurityError("Selecciona al menos un producto para el lote de descuentos.")

    is_rotation_cut = bool(body.get("is_rotation_cut"))
    password = body.get("password") or ""
    reason = str(body.get("reason") or "Lote generado desde Análisis de inventario (local)").strip()
    batch_name = str(body.get("name") or f"Lote Análisis de inventario {today_iso()}").strip()
    start_date = str(body.get("start_date") or today_iso()).strip()
    end_date = str(body.get("end_date") or (get_as_of_date(conn) + timedelta(days=30)).isoformat()).strip()
    apply_now = bool(body.get("apply_now"))

    params = load_param_resolver(conn)
    needs_margin_cut_auth = False
    needs_off_ladder_auth = False
    validated_lines: List[Dict[str, Any]] = []

    for it in items:
        pid = _parse_int_arg(it.get("product_id"))
        if pid is None:
            continue
        prow = conn.execute("SELECT * FROM products WHERE id = ?", (int(pid),)).fetchone()
        if not prow:
            continue
        prod = dict(prow)
        req_disc = float(it.get("suggested_discount_pct") if it.get("suggested_discount_pct") is not None else it.get("new_discount_pct", 0.0))
        try:
            check = validate_discount_assignment(
                prod,
                req_disc,
                params,
                override_authorized=False,
                margin_floor_waived=False,
            )
        except DiscountOverrideRequired:
            needs_off_ladder_auth = True
            check = validate_discount_assignment(
                prod,
                req_disc,
                params,
                override_authorized=True,
                margin_floor_waived=is_rotation_cut,
            )
        except ValueError:
            if is_rotation_cut:
                needs_margin_cut_auth = True
                check = validate_discount_assignment(
                    prod,
                    req_disc,
                    params,
                    override_authorized=True,
                    margin_floor_waived=True,
                )
            else:
                raise
        validated_lines.append({
            "product": prod,
            "old_discount_pct": float(prod.get("current_discount_pct") or 0.0),
            "new_discount_pct": float(req_disc),
            "margin_after_pct": float(check.get("margin_after_pct", 0.0)),
            "reason": str(it.get("reason") or reason).strip(),
        })

    if not validated_lines:
        raise ValidationSecurityError("No se encontraron productos válidos para agregar al lote.")

    on_behalf_of = None
    if needs_margin_cut_auth or is_rotation_cut:
        auth = authorize_action(conn, user, "discount_margin_cut", password=password, reason=reason)
        on_behalf_of = auth.get("on_behalf_of")
        reason = auth["reason"]
    elif needs_off_ladder_auth:
        auth = authorize_action(conn, user, "discount_off_ladder", password=password, reason=reason)
        on_behalf_of = auth.get("on_behalf_of")
        reason = auth["reason"]
    else:
        auth = authorize_action(conn, user, "inventory_analysis_convert")
        on_behalf_of = auth.get("on_behalf_of")

    now = now_iso()
    batch_status = "vigente" if apply_now else "programado"
    cur = conn.execute(
        """
        INSERT INTO discount_batches (
            name, batch_type, start_date, end_date, status, version,
            created_by, approved_by, on_behalf_of, reason, odoo_pricelist_ref, created_at, updated_at
        ) VALUES (?, 'dinamico', ?, ?, ?, 1, ?, ?, ?, ?, NULL, ?, ?)
        """,
        (
            batch_name,
            start_date,
            end_date,
            batch_status,
            user["username"],
            user["username"],
            on_behalf_of,
            reason,
            now,
            now,
        ),
    )
    batch_id = int(cur.lastrowid)

    for vl in validated_lines:
        prod = vl["product"]
        conn.execute(
            """
            INSERT INTO discount_batch_lines (
                batch_id, product_id, old_discount_pct, suggested_discount_pct,
                new_discount_pct, margin_after_pct, reason, line_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'activo')
            """,
            (
                batch_id,
                int(prod["id"]),
                vl["old_discount_pct"],
                vl["new_discount_pct"],
                vl["new_discount_pct"],
                vl["margin_after_pct"],
                vl["reason"],
            ),
        )
        if apply_now:
            conn.execute(
                "UPDATE products SET current_discount_pct = ? WHERE id = ?",
                (vl["new_discount_pct"], int(prod["id"])),
            )
            record_audit(
                conn,
                product_id=int(prod["id"]),
                entity_type="product",
                entity_id=int(prod["id"]),
                field_name="current_discount_pct",
                old_value=vl["old_discount_pct"],
                new_value=vl["new_discount_pct"],
                user=user,
                reason=reason,
                on_behalf_of=on_behalf_of,
            )

    record_audit(
        conn,
        entity_type="discount_batch",
        entity_id=batch_id,
        field_name="create_from_inventory_analysis",
        old_value=None,
        new_value=f"status={batch_status}|lines={len(validated_lines)}|rotation_cut={int(is_rotation_cut)}",
        user=user,
        reason=reason,
        on_behalf_of=on_behalf_of,
    )
    conn.commit()
    if apply_now:
        trigger_recompute(conn)
    else:
        invalidate_caches()
    return json_ok(
        {
            "batch_id": batch_id,
            "status": batch_status,
            "lines_count": len(validated_lines),
            "odoo_sync_pending": True,
        },
        user,
        status=201,
    )


@inventory_analysis_bp.route("/api/inventory-analysis/actions/po-action", methods=["POST"])
@auth_required("analisis_inventario")
def record_po_action():
    """Registra una instrucción de pausar / reducir / cancelar sobre una orden sin modificarla sola (Sec. 12)."""
    conn = get_db()
    user = g.current_user
    body = request.get_json(silent=True) or {}
    po_id = _parse_int_arg(body.get("po_id"))
    product_id = _parse_int_arg(body.get("product_id"))
    action = str(body.get("action") or "").strip().lower()
    if action not in ("pausar", "reducir", "cancelar"):
        raise ValidationSecurityError("Acción inválida sobre la orden. Usa: pausar, reducir o cancelar.")
    note = str(body.get("reason") or body.get("note") or "").strip()
    if not note:
        note = validate_reason(note)
    password = body.get("password") or ""

    if action == "cancelar":
        auth = authorize_action(conn, user, "inventory_analysis_approve", password=password, reason=note)
    else:
        auth = authorize_action(conn, user, "inventory_analysis_po_action", reason=note)

    po_number = ""
    if po_id is not None:
        po_row = conn.execute("SELECT id, po_number, notes FROM purchase_orders WHERE id = ?", (int(po_id),)).fetchone()
        if not po_row:
            raise ValidationSecurityError("La orden de compra indicada no existe.")
        po_number = po_row["po_number"]
        existing_notes = (po_row["notes"] or "").strip()
        stamped = f"[{today_iso()} | {user['username']} | {action.upper()}] {note}"
        new_notes = f"{existing_notes}\n{stamped}".strip() if existing_notes else stamped
        # Regla Sec. 12: la orden NO se modifica sola (solo se agrega nota y tarea para Compras)
        conn.execute(
            "UPDATE purchase_orders SET notes = ? WHERE id = ?",
            (new_notes, int(po_id)),
        )

    compras_user = conn.execute(
        "SELECT id, full_name FROM users WHERE role = 'compras' AND active = 1 ORDER BY id LIMIT 1"
    ).fetchone()
    now = now_iso()
    task_text = (
        f"[Análisis de inventario — {action.upper()}] "
        f"{f'Orden {po_number}: ' if po_number else ''}{note}"
    )
    t_cur = conn.execute(
        """
        INSERT INTO comments_tasks (
            product_id, po_id, entry_type, text, author_id, author_name,
            assignee_id, assignee_name, due_date, status, created_at, updated_at
        ) VALUES (?, ?, 'tarea', ?, ?, ?, ?, ?, ?, 'abierta', ?, ?)
        """,
        (
            product_id,
            po_id,
            task_text,
            int(user["id"]),
            user["full_name"],
            int(compras_user["id"]) if compras_user else None,
            compras_user["full_name"] if compras_user else "Compras",
            (get_as_of_date(conn) + timedelta(days=7)).isoformat(),
            now,
            now,
        ),
    )
    task_id = int(t_cur.lastrowid)

    record_audit(
        conn,
        product_id=product_id,
        entity_type="purchase_order",
        entity_id=po_id,
        field_name=f"po_action_{action}",
        old_value=None,
        new_value=f"task_id={task_id}|note={note}",
        user=user,
        reason=note,
        on_behalf_of=auth.get("on_behalf_of"),
    )
    conn.commit()
    invalidate_caches()
    return json_ok(
        {
            "task_id": task_id,
            "po_id": po_id,
            "po_number": po_number,
            "action": action,
            "po_modified_automatically": False,
            "odoo_sync_pending": True,
        },
        user,
        status=201,
    )


@inventory_analysis_bp.route("/api/inventory-analysis/actions/po-bet", methods=["POST"])
@auth_required("analisis_inventario")
def mark_po_as_bet():
    """Dirección marca una orden como apuesta con motivo y fecha de revisión (Sec. 3, 11)."""
    conn = get_db()
    user = g.current_user
    body = request.get_json(silent=True) or {}
    product_id = _parse_int_arg(body.get("product_id"))
    po_id = _parse_int_arg(body.get("po_id"))
    review_date = str(body.get("review_date") or "").strip()
    reason = str(body.get("reason") or "").strip()
    password = body.get("password") or ""

    if product_id is None:
        raise ValidationSecurityError("Debes indicar el producto (product_id).")
    if len(review_date) != 10 or review_date[4] != "-" or review_date[7] != "-":
        raise ValidationSecurityError("Debes indicar una fecha de revisión válida (AAAA-MM-DD).")

    auth = authorize_action(
        conn,
        user,
        "inventory_analysis_po_bet",
        password=password,
        reason=reason,
    )
    now = now_iso()
    cur = conn.execute(
        """
        INSERT INTO purchase_order_bets (
            po_id, product_id, reason, review_date, active, created_by, on_behalf_of, created_at
        ) VALUES (?, ?, ?, ?, 1, ?, ?, ?)
        """,
        (po_id, int(product_id), auth["reason"], review_date, user["username"], auth.get("on_behalf_of"), now),
    )
    bet_id = int(cur.lastrowid)
    record_audit(
        conn,
        product_id=int(product_id),
        entity_type="purchase_order_bet",
        entity_id=bet_id,
        field_name="po_bet_created",
        old_value=None,
        new_value=f"po_id={po_id}|review_date={review_date}",
        user=user,
        reason=auth["reason"],
        on_behalf_of=auth.get("on_behalf_of"),
    )
    conn.commit()
    invalidate_caches()
    return json_ok(
        {
            "bet_id": bet_id,
            "product_id": int(product_id),
            "po_id": po_id,
            "review_date": review_date,
            "reason": auth["reason"],
        },
        user,
        status=201,
    )


# ===========================================================================
# 4. SECCIÓN 14: REVISIÓN EN 2 MOMENTOS PARA REGRESOS A CEDIS (100% LOCAL)
# ===========================================================================

def _validate_image_bytes(raw: bytes, fname: str) -> str:
    """Valida que los bytes sean una imagen real (JPEG/PNG/WEBP) y devuelve su MIME seguro."""
    if not raw:
        raise ValidationSecurityError(f"La foto '{fname}' está vacía.")
    if len(raw) > MAX_PHOTO_BYTES:
        raise ValidationSecurityError(f"La foto '{fname}' supera el límite de 8 MB.")
    try:
        with PILImage.open(io.BytesIO(raw)) as img:
            fmt = (img.format or "").upper()
            img.verify()
    except Exception as exc:
        raise ValidationSecurityError(f"El archivo '{fname}' no es una imagen válida (solo JPG, PNG o WEBP).") from exc
    mime = PIL_FORMAT_TO_MIME.get(fmt)
    if not mime:
        raise ValidationSecurityError(f"Formato de imagen no permitido en '{fname}' ({fmt}). Usa JPG, PNG o WEBP.")
    return mime


def _extract_store_inspection_inputs() -> Tuple[Dict[str, Any], List[Tuple[str, bytes, str]]]:
    """Acepta multipart/form-data (archivos reales) o JSON (fotos en base64) validando imagen real con Pillow."""
    photos: List[Tuple[str, bytes, str]] = []
    if request.content_type and "multipart/form-data" in request.content_type.lower():
        raw_payload = request.form.get("payload")
        if raw_payload:
            try:
                data = json.loads(raw_payload)
            except (ValueError, TypeError) as exc:
                raise ValidationSecurityError("El campo 'payload' debe ser un JSON válido.") from exc
            if not isinstance(data, dict):
                raise ValidationSecurityError("El campo 'payload' debe ser un objeto JSON.")
        else:
            data = dict(request.form)
            if isinstance(data.get("checklist"), str):
                try:
                    data["checklist"] = json.loads(data["checklist"])
                except (ValueError, TypeError) as exc:
                    raise ValidationSecurityError("El campo 'checklist' debe ser un JSON válido.") from exc
        for key in request.files:
            for fs in request.files.getlist(key):
                if not fs or not fs.filename:
                    continue
                if len(photos) >= MAX_PHOTOS_PER_REQUEST:
                    raise ValidationSecurityError(
                        f"Se permiten como máximo {MAX_PHOTOS_PER_REQUEST} fotos por revisión."
                    )
                raw = fs.read(MAX_PHOTO_BYTES + 1)
                if not raw:
                    continue
                safe_name = Path(fs.filename).name
                mime = _validate_image_bytes(raw, safe_name)
                photos.append((safe_name, raw, mime))
        return data, photos

    data = request.get_json(silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValidationSecurityError("El cuerpo de la solicitud debe ser un objeto JSON válido.")
    raw_photos = data.get("photos") or []
    if not isinstance(raw_photos, list):
        raise ValidationSecurityError("El campo 'photos' debe ser una lista.")
    if len(raw_photos) > MAX_PHOTOS_PER_REQUEST:
        raise ValidationSecurityError(
            f"Se permiten como máximo {MAX_PHOTOS_PER_REQUEST} fotos por revisión."
        )
    max_b64_len = (MAX_PHOTO_BYTES * 4 // 3) + 64
    for ph in raw_photos:
        if not isinstance(ph, dict):
            continue
        fname = Path(str(ph.get("filename") or "foto.jpg").strip()).name
        b64 = str(ph.get("content_base64") or "").strip()
        if "," in b64 and b64.lower().startswith("data:"):
            b64 = b64.split(",", 1)[1]
        if not b64:
            continue
        if len(b64) > max_b64_len:
            raise ValidationSecurityError(f"La foto '{fname}' supera el límite de 8 MB.")
        try:
            raw = base64.b64decode(b64, validate=True)
        except Exception as exc:
            raise ValidationSecurityError(f"Foto '{fname}' con base64 inválido.") from exc
        mime = _validate_image_bytes(raw, fname)
        photos.append((fname, raw, mime))
    return data, photos


@inventory_analysis_bp.route("/api/inventory-analysis/returns/inspect-store", methods=["POST"])
@auth_required("analisis_inventario")
def inspect_return_at_store():
    """Momento 1 (Tienda): checklist de 8 puntos + mínimo 2 fotos -> mueve pieza localmente a CEDIS Revisión."""
    conn = get_db()
    user = g.current_user
    data, photos = _extract_store_inspection_inputs()

    product_id = _parse_int_arg(data.get("product_id"))
    origin_store_id = _parse_int_arg(data.get("origin_store_id") or data.get("store_id"))
    if product_id is None or origin_store_id is None:
        raise ValidationSecurityError("Debes indicar product_id y origin_store_id.")

    check_store_scope(user, origin_store_id)
    authorize_action(conn, user, "inventory_analysis_inspect_store")

    checklist = data.get("checklist") or {}
    if not isinstance(checklist, dict):
        raise ValidationSecurityError("El checklist de estado es obligatorio.")
    missing_keys = [
        lbl for key, lbl in INSPECTION_CHECKLIST_KEYS
        if key not in checklist or str(checklist.get(key) or "").strip() == ""
    ]
    if missing_keys:
        raise ValidationSecurityError(
            "Completa todos los puntos del checklist antes de enviar a CEDIS: " + ", ".join(missing_keys) + "."
        )

    if len(photos) < 2:
        raise ValidationSecurityError("Se requieren al menos 2 fotos obligatorias antes de sacar la pieza de tienda.")

    prod = conn.execute("SELECT id, sku, name FROM products WHERE id = ?", (int(product_id),)).fetchone()
    if not prod:
        raise ValidationSecurityError("El producto indicado no existe.")

    raw_qty = data.get("qty") if data.get("qty") is not None else data.get("pieces")
    if raw_qty is None or str(raw_qty).strip() == "":
        qty = 1
    else:
        if isinstance(raw_qty, bool):
            raise ValidationSecurityError("La cantidad de piezas (qty) debe ser un entero positivo.")
        parsed_qty = _parse_int_arg(raw_qty)
        if parsed_qty is None or parsed_qty <= 0:
            raise ValidationSecurityError("La cantidad de piezas (qty) debe ser un entero positivo.")
        qty = parsed_qty

    raw_floor_days = (
        data.get("floor_days_at_return")
        if data.get("floor_days_at_return") is not None
        else data.get("days_no_sale")
    )
    if raw_floor_days is None or str(raw_floor_days).strip() == "":
        floor_days = 0
    else:
        if isinstance(raw_floor_days, bool):
            raise ValidationSecurityError("Los días en piso deben ser un entero mayor o igual a 0.")
        parsed_floor_days = _parse_int_arg(raw_floor_days)
        if parsed_floor_days is None or parsed_floor_days < 0:
            raise ValidationSecurityError("Los días en piso deben ser un entero mayor o igual a 0.")
        floor_days = parsed_floor_days
    exchange_request_id = _parse_int_arg(data.get("exchange_request_id"))
    exchange_line_id = _parse_int_arg(data.get("exchange_line_id"))
    cut_id = _parse_int_arg(data.get("cut_id"))
    notes = str(data.get("notes") or "").strip()
    now = now_iso()

    # Validar correspondencia estricta de solicitud/línea con tienda y producto (o auto-vincular línea abierta)
    if exchange_line_id is not None:
        ln_chk = conn.execute(
            """
            SELECT erl.id, erl.request_id, erl.product_id, erl.line_status, er.store_id
            FROM exchange_request_lines erl
            JOIN exchange_requests er ON er.id = erl.request_id
            WHERE erl.id = ?
            """,
            (int(exchange_line_id),),
        ).fetchone()
        if not ln_chk or int(ln_chk["store_id"]) != int(origin_store_id) or int(ln_chk["product_id"]) != int(product_id):
            raise ValidationSecurityError("La línea de intercambio indicada no corresponde a esta tienda y producto.")
        if ln_chk["line_status"] in ("en_revision", "realizada"):
            raise ValidationSecurityError("Esta línea de regreso ya está en revisión o realizada.")
        exchange_request_id = int(ln_chk["request_id"])
    elif exchange_request_id is not None:
        rq_chk = conn.execute(
            "SELECT id, store_id, status FROM exchange_requests WHERE id = ?",
            (int(exchange_request_id),),
        ).fetchone()
        if not rq_chk or int(rq_chk["store_id"]) != int(origin_store_id):
            raise ValidationSecurityError("La solicitud de intercambio indicada no corresponde a esta tienda.")
        ln_auto = conn.execute(
            """
            SELECT id FROM exchange_request_lines
            WHERE request_id = ? AND product_id = ? AND line_status IN ('pendiente', 'aprobada')
            ORDER BY id LIMIT 1
            """,
            (int(exchange_request_id), int(product_id)),
        ).fetchone()
        if ln_auto:
            exchange_line_id = int(ln_auto["id"])
    else:
        ln_auto = conn.execute(
            """
            SELECT erl.id, erl.request_id
            FROM exchange_request_lines erl
            JOIN exchange_requests er ON er.id = erl.request_id
            WHERE er.store_id = ? AND erl.product_id = ?
              AND erl.movement_kind = 'Regresa a CEDIS'
              AND erl.line_status IN ('pendiente', 'aprobada')
            ORDER BY erl.id DESC LIMIT 1
            """,
            (int(origin_store_id), int(product_id)),
        ).fetchone()
        if ln_auto:
            exchange_line_id = int(ln_auto["id"])
            exchange_request_id = int(ln_auto["request_id"])

    # Primero mover saldo localmente y escribir BD; si falla, limpiar archivos escritos
    pdir = _photos_dir()
    saved_files: List[Tuple[str, str, str, int]] = []
    written_paths: List[Path] = []
    try:
        cedis_rev_id = _ensure_location(
            conn, "cedis_revision", code_fallback="CEDIS_REVISION", name_fallback="CEDIS — Revisión de regreso", is_sellable=0
        )
        _deduct_from_store_locations(conn, int(product_id), int(origin_store_id), qty, now)
        _adjust_balance(conn, int(product_id), cedis_rev_id, qty, now, enforce_available=True)

        for orig_name, raw_bytes, mime in photos:
            file_key = f"insp_{product_id}_{origin_store_id}_{uuid.uuid4().hex[:12]}.photo"
            target_path = pdir / file_key
            target_path.write_bytes(raw_bytes)
            written_paths.append(target_path)
            saved_files.append((orig_name, file_key, mime, len(raw_bytes)))

        cur = conn.execute(
            """
            INSERT INTO return_inspections (
                exchange_request_id, exchange_line_id, cut_id, product_id, origin_store_id,
                qty, floor_days_at_return, stage, checklist_json, matches_store_declaration,
                verdict, destination_location_type, notes, inspected_by, inspected_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'tienda', ?, NULL, 'pendiente', 'cedis_revision', ?, ?, ?, ?)
            """,
            (
                exchange_request_id,
                exchange_line_id,
                cut_id,
                int(product_id),
                int(origin_store_id),
                qty,
                floor_days,
                json.dumps(checklist, ensure_ascii=False),
                notes,
                user["username"],
                now,
                now,
            ),
        )
        inspection_id = int(cur.lastrowid)

        photo_ids: List[int] = []
        for orig_name, file_key, mime, sz in saved_files:
            pcur = conn.execute(
                """
                INSERT INTO return_inspection_photos (
                    inspection_id, filename, file_key, mime_type, size_bytes, uploaded_by, uploaded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (inspection_id, orig_name, file_key, mime, sz, user["username"], now),
            )
            photo_ids.append(int(pcur.lastrowid))

        if exchange_line_id is not None:
            conn.execute(
                "UPDATE exchange_request_lines SET line_status = 'en_revision' WHERE id = ?",
                (int(exchange_line_id),),
            )
        if exchange_request_id is not None:
            conn.execute(
                "UPDATE exchange_requests SET status = 'en_revision', updated_at = ? WHERE id = ?",
                (now, int(exchange_request_id)),
            )

        record_audit(
            conn,
            product_id=int(product_id),
            entity_type="return_inspection",
            entity_id=inspection_id,
            field_name="inspect_store",
            old_value=f"store={origin_store_id}",
            new_value=f"cedis_revision|qty={qty}|photos={len(photo_ids)}",
            user=user,
            reason=notes or "Revisión de salida en tienda con fotos hacia CEDIS Revisión",
        )
        conn.commit()
    except Exception:
        conn.rollback()
        for wp in written_paths:
            try:
                wp.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    invalidate_caches()
    return json_ok(
        {
            "inspection_id": inspection_id,
            "stage": "tienda",
            "location_type": "cedis_revision",
            "qty": qty,
            "photos_count": len(photo_ids),
            "photo_ids": photo_ids,
            "odoo_sync_pending": True,
        },
        user,
        status=201,
    )


@inventory_analysis_bp.route("/api/inventory-analysis/returns/inspect-cedis", methods=["POST"])
@auth_required("analisis_inventario")
def inspect_return_at_cedis():
    """Momento 2 (Almacén CEDIS): dictamina recepción y mueve localmente a CEDIS / Reparaciones / Outlet."""
    conn = get_db()
    user = g.current_user
    authorize_action(conn, user, "inventory_analysis_inspect_cedis")
    body = request.get_json(silent=True) or {}

    store_insp_id = _parse_int_arg(body.get("store_inspection_id"))
    if store_insp_id is None:
        raise ValidationSecurityError("Debes indicar la revisión de tienda (store_inspection_id).")

    store_insp_row = conn.execute(
        "SELECT * FROM return_inspections WHERE id = ? AND stage = 'tienda'",
        (int(store_insp_id),),
    ).fetchone()
    if not store_insp_row:
        raise ValidationSecurityError("No existe la revisión de tienda indicada.")
    store_insp = dict(store_insp_row)
    if store_insp["verdict"] != "pendiente":
        raise ValidationSecurityError("Esta pieza ya fue dictaminada en CEDIS.")

    verdict = str(body.get("verdict") or "").strip().lower()
    if verdict not in ("buen_estado", "detalle_reparable", "no_apta"):
        raise ValidationSecurityError("Dictamen inválido. Usa: buen_estado, detalle_reparable o no_apta.")

    matches_decl = 1 if body.get("matches_store_declaration", True) else 0
    notes = str(body.get("notes") or "").strip()
    checklist = body.get("checklist") or json.loads(store_insp.get("checklist_json") or "{}")

    pid = int(store_insp["product_id"])
    origin_store_id = int(store_insp["origin_store_id"])
    qty = max(1, int(store_insp["qty"] or 1))
    floor_days = int(store_insp["floor_days_at_return"] or 0)
    now = now_iso()
    as_of = get_as_of_date(conn)

    cedis_rev_id = _ensure_location(
        conn, "cedis_revision", code_fallback="CEDIS_REVISION", name_fallback="CEDIS — Revisión de regreso", is_sellable=0
    )

    if verdict == "buen_estado":
        dest_type = "cedis"
        dest_loc_id = _ensure_location(conn, "cedis", code_fallback="CEDIS", name_fallback="CEDIS", is_sellable=1)
    elif verdict == "detalle_reparable":
        dest_type = "reparaciones"
        dest_loc_id = _ensure_location(conn, "reparaciones", code_fallback="REPARACIONES", name_fallback="Reparaciones", is_sellable=0)
    else:
        dest_type = "outlet"
        outlet_row = conn.execute("SELECT id FROM locations WHERE location_type = 'outlet' LIMIT 1").fetchone()
        if outlet_row:
            dest_loc_id = int(outlet_row["id"])
        else:
            dest_type = "rezagados"
            dest_loc_id = _ensure_location(conn, "rezagados", code_fallback="REZAGADOS", name_fallback="Rezagados", is_sellable=1)

    # Reclamo atómico condicional antes de mover inventario (evita doble dictamen concurrente)
    claim = conn.execute(
        """
        UPDATE return_inspections
        SET verdict = ?, destination_location_type = ?
        WHERE id = ? AND stage = 'tienda' AND verdict = 'pendiente'
        """,
        (verdict, dest_type, int(store_insp_id)),
    )
    if claim.rowcount != 1:
        conn.rollback()
        raise ValidationSecurityError("Esta pieza ya fue dictaminada en CEDIS.")

    # Movimiento local de saldo: CEDIS_REVISION -> destino final (conservación estricta)
    _adjust_balance(conn, pid, cedis_rev_id, -qty, now, enforce_available=True)
    _adjust_balance(conn, pid, dest_loc_id, qty, now, enforce_available=True)

    cur = conn.execute(
        """
        INSERT INTO return_inspections (
            exchange_request_id, exchange_line_id, cut_id, product_id, origin_store_id,
            qty, floor_days_at_return, stage, checklist_json, matches_store_declaration,
            verdict, destination_location_type, notes, inspected_by, inspected_at, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'cedis', ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            store_insp.get("exchange_request_id"),
            store_insp.get("exchange_line_id"),
            store_insp.get("cut_id"),
            pid,
            origin_store_id,
            qty,
            floor_days,
            json.dumps(checklist, ensure_ascii=False),
            matches_decl,
            verdict,
            dest_type,
            notes,
            user["username"],
            now,
            now,
        ),
    )
    cedis_insp_id = int(cur.lastrowid)

    flag_id: Optional[int] = None
    cooldown_ids: List[int] = []
    liquidation_discount_applied: Optional[float] = None

    if verdict == "buen_estado":
        fcur = conn.execute(
            """
            INSERT INTO unit_exhibition_flags (
                product_id, location_id, origin_store_id, source_inspection_id,
                qty, floor_days, flag_label, returned_date, active, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'estuvo en exhibición', ?, 1, ?)
            """,
            (pid, dest_loc_id, origin_store_id, cedis_insp_id, qty, floor_days, as_of.isoformat(), now),
        )
        flag_id = int(fcur.lastrowid)

        params = load_param_resolver(conn)
        cd_store_days = int(params("inv_analysis_return_same_store_cooldown_days", default=90) or 90)
        cd_unexh_days = int(params("inv_analysis_return_unexhibited_cooldown_days", default=60) or 60)

        c1 = conn.execute(
            """
            INSERT INTO movement_cooldowns (
                product_id, store_id, cooldown_kind, started_date, until_date,
                source_entity_type, source_entity_id, created_at
            ) VALUES (?, ?, 'resuggest_store_90d', ?, ?, 'return_inspection', ?, ?)
            """,
            (pid, origin_store_id, as_of.isoformat(), (as_of + timedelta(days=cd_store_days)).isoformat(), cedis_insp_id, now),
        )
        c2 = conn.execute(
            """
            INSERT INTO movement_cooldowns (
                product_id, store_id, cooldown_kind, started_date, until_date,
                source_entity_type, source_entity_id, created_at
            ) VALUES (?, NULL, 'almacen_sin_exhibir_60d', ?, ?, 'return_inspection', ?, ?)
            """,
            (pid, as_of.isoformat(), (as_of + timedelta(days=cd_unexh_days)).isoformat(), cedis_insp_id, now),
        )
        cooldown_ids = [int(c1.lastrowid), int(c2.lastrowid)]
    elif verdict == "no_apta":
        # Marca a nivel de unidad/lote en outlet sin alterar el descuento global de unidades sanas
        fcur = conn.execute(
            """
            INSERT INTO unit_exhibition_flags (
                product_id, location_id, origin_store_id, source_inspection_id,
                qty, floor_days, flag_label, returned_date, active, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'no apta — liquidación outlet 55%', ?, 1, ?)
            """,
            (pid, dest_loc_id, origin_store_id, cedis_insp_id, qty, floor_days, as_of.isoformat(), now),
        )
        flag_id = int(fcur.lastrowid)
        liquidation_discount_applied = 55.0
        record_audit(
            conn,
            product_id=pid,
            entity_type="unit_exhibition_flag",
            entity_id=flag_id,
            field_name="unit_liquidation_55",
            old_value="cedis_revision",
            new_value=f"{dest_type}|qty={qty}|discount=55%",
            user=user,
            reason="Pieza dictaminada no apta en recepción CEDIS: marcada para liquidación en outlet sin alterar piezas sanas",
        )

    if store_insp.get("exchange_line_id"):
        conn.execute(
            "UPDATE exchange_request_lines SET line_status = 'realizada' WHERE id = ?",
            (int(store_insp["exchange_line_id"]),),
        )
    if store_insp.get("exchange_request_id"):
        req_id = int(store_insp["exchange_request_id"])
        pending_lines = conn.execute(
            "SELECT COUNT(*) FROM exchange_request_lines WHERE request_id = ? AND line_status != 'realizada'",
            (req_id,),
        ).fetchone()[0]
        if int(pending_lines or 0) == 0:
            conn.execute(
                "UPDATE exchange_requests SET status = 'realizada', updated_at = ? WHERE id = ?",
                (now, req_id),
            )
            conn.execute(
                """
                UPDATE inventory_analysis_cut_items
                SET status = 'ejecutada', executed_at = ?
                WHERE linked_entity_type = 'exchange_request' AND linked_entity_id = ?
                """,
                (now, req_id),
            )

    record_audit(
        conn,
        product_id=pid,
        entity_type="return_inspection",
        entity_id=cedis_insp_id,
        field_name="inspect_cedis",
        old_value="cedis_revision",
        new_value=f"verdict={verdict}|dest={dest_type}|matches_decl={matches_decl}",
        user=user,
        reason=notes or f"Dictamen de recepción CEDIS: {verdict}",
    )
    conn.commit()
    trigger_recompute(conn)
    return json_ok(
        {
            "inspection_id": cedis_insp_id,
            "store_inspection_id": int(store_insp_id),
            "verdict": verdict,
            "destination_location_type": dest_type,
            "exhibition_flag_id": flag_id,
            "cooldown_ids": cooldown_ids,
            "liquidation_discount_applied": liquidation_discount_applied,
            "odoo_sync_pending": True,
        },
        user,
        status=201,
    )


@inventory_analysis_bp.route("/api/inventory-analysis/returns/photos/<int:photo_id>", methods=["GET"])
@auth_required("analisis_inventario")
def get_return_inspection_photo(photo_id: int):
    conn = get_db()
    user = g.current_user
    row = conn.execute(
        """
        SELECT ph.*, ri.origin_store_id
        FROM return_inspection_photos ph
        JOIN return_inspections ri ON ri.id = ph.inspection_id
        WHERE ph.id = ?
        """,
        (int(photo_id),),
    ).fetchone()
    if not row:
        raise ValidationSecurityError("La foto solicitada no existe.")
    if user["role"] == "gerente_tienda":
        check_store_scope(user, row["origin_store_id"])

    pdir = _photos_dir().resolve()
    fpath = (pdir / os.path.basename(row["file_key"])).resolve()
    if pdir not in fpath.parents or not fpath.is_file():
        raise ValidationSecurityError("Archivo de foto no disponible en disco.")
    safe_mime = row["mime_type"] if row["mime_type"] in PIL_FORMAT_TO_MIME.values() else "application/octet-stream"
    return Response(
        fpath.read_bytes(),
        mimetype=safe_mime,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; img-src 'self'",
        },
    )


# ===========================================================================
# 5. COMUNICADO DE TIENDA (ETIQUETAS IMPRIMIBLES HTML Y EXCEL — SIN COSTOS)
# ===========================================================================

@inventory_analysis_bp.route("/api/inventory-analysis/store-comunicado/<int:store_id>", methods=["GET"])
@auth_required("analisis_inventario")
def export_store_comunicado(store_id: int):
    """Genera comunicado de tienda (HTML imprimible con etiquetas o Excel .xlsx) sin costos ni márgenes."""
    conn = get_db()
    user = g.current_user
    check_store_scope(user, store_id)

    st_row = conn.execute("SELECT id, code, name FROM stores WHERE id = ?", (int(store_id),)).fetchone()
    if not st_row:
        raise ValidationSecurityError("Tienda no encontrada.")

    result = compute_inventory_analysis(conn, store_filter=int(store_id))
    rows = (result.get("store_views") or {}).get(str(int(store_id)), [])
    fmt = str(request.args.get("format") or "html").strip().lower()

    if fmt == "xlsx":
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = f"Comunicado {st_row['code']}"[:31]
        headers = [
            "Clave",
            "Producto",
            "Categoría",
            "Movimiento",
            "Detalle",
            "Piezas",
            "Días sin venta",
            "Descuento (%)",
            "Precio lista",
            "Precio con descuento",
            "Explicación",
        ]
        hdr_fill = PatternFill("solid", fgColor="1E293B")
        hdr_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
        border = Border(
            left=Side(style="thin", color="E2E8F0"),
            right=Side(style="thin", color="E2E8F0"),
            top=Side(style="thin", color="E2E8F0"),
            bottom=Side(style="thin", color="E2E8F0"),
        )
        ws.append(headers)
        for ci in range(1, len(headers) + 1):
            c = ws.cell(row=1, column=ci)
            c.fill = hdr_fill
            c.font = hdr_font
            c.alignment = Alignment(horizontal="center", vertical="center")
            c.border = border

        for r in rows:
            disc_price = "Revisar precio" if r.get("price_review_flag") else r.get("discounted_price")
            ws.append([
                r.get("sku") or "",
                r.get("name") or "",
                r.get("category") or "",
                r.get("movement") or "",
                r.get("movement_detail") or "",
                int(r.get("pieces") or 1),
                r.get("days_label") or "—",
                int(round(float(r.get("suggested_discount_pct") or 0))),
                float(r.get("list_price") or 0),
                disc_price,
                r.get("movement_explanation") or "",
            ])
        for ri in range(2, ws.max_row + 1):
            for ci in range(1, len(headers) + 1):
                c = ws.cell(row=ri, column=ci)
                c.border = border
                if ci in (9, 10) and isinstance(c.value, (int, float)):
                    c.number_format = "$#,##0"
        widths = [18, 36, 18, 22, 28, 10, 16, 14, 15, 18, 52]
        for idx, w in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(idx)].width = w

        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        fname = f"comunicado_{st_row['code'].lower()}_{result['cut_date']}.xlsx"
        return Response(
            buf.getvalue(),
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )

    # HTML imprimible con foto, clave, producto, movimiento, descuento múltiplo de 5 y precio con descuento
    cards_html: List[str] = []
    for r in rows:
        img_tag = (
            f'<img src="{html.escape(r["photo_product_url"])}" alt="" style="width:72px;height:72px;object-fit:contain;border:1px solid #e5e7eb;border-radius:6px;background:#fff;" />'
            if r.get("photo_product_url")
            else '<div style="width:72px;height:72px;border:1px solid #e5e7eb;border-radius:6px;display:flex;align-items:center;justify-content:center;color:#94a3b8;font-size:11px;">Sin foto</div>'
        )
        disc_pct = int(round(float(r.get("suggested_discount_pct") or 0)))
        list_p = f"${float(r.get('list_price') or 0):,.0f}"
        disc_p = (
            "Revisar precio"
            if r.get("price_review_flag")
            else (f"${float(r.get('discounted_price') or 0):,.0f}" if r.get("discounted_price") is not None else "—")
        )
        cards_html.append(
            f"""
            <div style="border:1px solid #d1d5db;border-radius:8px;padding:12px;display:flex;gap:12px;align-items:flex-start;break-inside:avoid;">
              {img_tag}
              <div style="flex:1;">
                <div style="font-weight:700;font-size:14px;">{html.escape(r.get('name') or '')}</div>
                <div style="color:#475569;font-size:12px;margin-bottom:6px;">Clave: {html.escape(r.get('sku') or '')} · {html.escape(r.get('category') or '')}</div>
                <div style="display:flex;flex-wrap:wrap;gap:8px;font-size:12px;margin-bottom:6px;">
                  <span style="background:#f1f5f9;padding:2px 8px;border-radius:4px;font-weight:600;">{html.escape(r.get('movement') or '')}</span>
                  <span>Piezas: <strong>{int(r.get('pieces') or 1)}</strong></span>
                  <span>Descuento: <strong>{disc_pct}%</strong></span>
                  <span>Lista: {list_p}</span>
                  <span>Precio final: <strong>{disc_p}</strong></span>
                </div>
                <div style="font-size:12px;color:#334155;">{html.escape(r.get('movement_explanation') or '')}</div>
              </div>
            </div>
            """
        )

    doc = f"""<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8" />
  <title>Comunicado de tienda — {html.escape(st_row['name'])} ({html.escape(result['cut_date'])})</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; color: #0f172a; margin: 20px; }}
    .grid {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }}
    @media print {{ .no-print {{ display: none; }} .grid {{ grid-template-columns: 1fr 1fr; }} }}
  </style>
</head>
<body>
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:16px;">
    <div>
      <h1 style="margin:0;font-size:20px;">Comunicado de movimientos y etiquetas — {html.escape(st_row['name'])}</h1>
      <div style="color:#475569;font-size:13px;">Corte: {html.escape(result['cut_date'])} · {len(rows)} movimientos</div>
    </div>
    <button class="no-print" onclick="window.print()" style="padding:8px 14px;cursor:pointer;">Imprimir</button>
  </div>
  <div class="grid">
    {''.join(cards_html) if cards_html else '<p>Sin movimientos sugeridos para esta tienda en el corte actual.</p>'}
  </div>
</body>
</html>"""
    return Response(doc, mimetype="text/html; charset=utf-8")


# ===========================================================================
# 6. MIGRACIÓN A MÚLTIPLOS DE 5 Y REPORTE DE DESCUENTOS MIGRADOS (SEC. 6)
# ===========================================================================

@inventory_analysis_bp.route("/api/inventory-analysis/migrate-discounts-5", methods=["POST"])
@auth_required("analisis_inventario")
def run_migrate_discounts_to_5():
    conn = get_db()
    user = g.current_user
    body = request.get_json(silent=True) or {}
    password = body.get("password") or ""
    reason = str(body.get("reason") or "Migración única de descuentos vigentes a múltiplos de 5").strip()
    authorize_action(
        conn,
        user,
        "inventory_analysis_approve",
        password=password,
        reason=reason,
    )
    ensure_engine_parameters(conn)
    report = migrate_discounts_to_multiples_of_5(conn, actor=user["username"], user=user)
    conn.commit()
    if report.get("migrated_count", 0) > 0:
        trigger_recompute(conn)
    else:
        invalidate_caches()
    return json_ok(report, user)


@inventory_analysis_bp.route("/api/inventory-analysis/discount-migration-report", methods=["GET"])
@auth_required("analisis_inventario")
def get_discount_migration_report():
    conn = get_db()
    user = g.current_user
    rows = rows_to_dicts(
        conn.execute(
            """
            SELECT m.*, p.name AS product_name, p.category
            FROM discount_migration_log m
            LEFT JOIN products p ON p.id = m.product_id
            ORDER BY m.migrated_at DESC, m.id DESC
            LIMIT 500
            """
        ).fetchall()
    )
    return json_ok({"migrated": rows, "count": len(rows)}, user)


# ===========================================================================
# 7. DOC 5 (COMPLEMENTO 28 DIC 2026) — RESUMEN Y EXPORTACIONES EXCEL (SEC. 9)
# ===========================================================================

def _parse_as_of_arg(raw: Optional[str]) -> Optional[date]:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError as exc:
        raise ValidationSecurityError("El parámetro 'as_of' debe tener formato YYYY-MM-DD.") from exc


def _doc5_visibility_flags(conn: sqlite3.Connection, user: Dict[str, Any]) -> Tuple[bool, Optional[int]]:
    """Devuelve `(hide_financials, own_store_id)` respetando gerente_tienda y role_permissions."""
    if user.get("role") == "gerente_tienda":
        sid = int(user["store_id"]) if user.get("store_id") is not None else -1
        return True, sid
    cost_acc = get_field_access_for_user(conn, user, "cost")
    hide_fin = not bool(cost_acc.get("visible", True))
    own_store_only = False
    try:
        check_store_scope(user, -1, conn=conn)
    except PermissionDeniedError:
        own_store_only = True
    own_sid = (int(user["store_id"]) if user.get("store_id") is not None else -1) if own_store_only else None
    return hide_fin, own_sid


def _build_doc5_winners_by_store(
    ctx: Dict[str, Any],
    disc: Dict[str, Any],
    *,
    own_store_id: Optional[int] = None,
) -> Dict[int, List[Dict[str, Any]]]:
    """Construye tabla de ganadores por tienda en memoria reutilizando `ctx` (0 consultas extra)."""
    top_n = max(1, int(ctx["params"]("inv_analysis_winners_top_n", default=10) or 10))
    stores_by_id = ctx["stores_by_id"]
    products_by_id = ctx["products_by_id"]
    disc_by_prod = disc.get("by_product") or {}
    sales_12m_by_store = ctx.get("sales_12m_by_store") or {}
    store_qty = ctx.get("store_qty") or {}
    cedis_qty = ctx.get("cedis_qty") or {}

    out: Dict[int, List[Dict[str, Any]]] = {}
    for sid in ctx["store_ids_ordered"]:
        if own_store_id is not None and sid != int(own_store_id):
            continue
        st_name = stores_by_id[sid]["name"]
        cands: List[Dict[str, Any]] = []
        for pid, st_sales in sales_12m_by_store.items():
            s12_st = float(st_sales.get(sid, 0.0))
            if s12_st <= 0 or pid not in products_by_id:
                continue
            p = products_by_id[pid]
            drec = disc_by_prod.get(pid)
            cands.append(
                {
                    "store_id": sid,
                    "store_name": st_name,
                    "product_id": pid,
                    "sku": p["sku"],
                    "name": p["name"],
                    "category": p["category"],
                    "store_sales_12m": round(s12_st, 1),
                    "store_qty": int(round(store_qty.get(pid, {}).get(sid, 0.0))),
                    "cedis_qty": int(round(cedis_qty.get(pid, 0.0))),
                    "adjusted_monthly_sales": drec["adjusted_monthly_sales"] if drec else round(s12_st / 12.0, 2),
                    "coverage_months": drec["coverage_months"] if drec else None,
                }
            )
        cands.sort(key=lambda r: (-r["store_sales_12m"], r["sku"]))
        ranked = []
        for rank, item in enumerate(cands[:top_n], start=1):
            item["rank"] = rank
            ranked.append(item)
        out[sid] = ranked
    return out


def _strip_doc5_row_for_json(row: Dict[str, Any], *, hide_financials: bool) -> Dict[str, Any]:
    """Limpia el dict interno `metrics` y campos financieros si aplica (JSON ligero y D3)."""
    cleaned: Dict[str, Any] = {}
    for k, v in row.items():
        if k == "metrics":
            continue
        if hide_financials and k in (
            "unit_cost",
            "cost_value",
            "margin_after_pct",
            "below_cost",
            "open_po_cost",
            "cedis_cost_value",
            "enter_cedis_cost_value",
        ):
            continue
        cleaned[k] = v
    return cleaned


def _compute_doc5_for_request(
    conn: sqlite3.Connection,
    *,
    as_of: Optional[date] = None,
    own_store_id: Optional[int] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[int, List[Dict[str, Any]]]]:
    """Ejecuta el motor DOC 5 en una sola pasada de BD devolviendo `(ctx, bundle, winners_by_store)`."""
    ctx = load_doc5_context(conn, as_of=as_of)
    prot = compute_protected_display_and_kit(conn, context=ctx)
    disc = compute_doc5_discount_suggestions(conn, context=ctx, protected_display=prot)
    red = compute_doc5_redistribution_plan(conn, context=ctx, protected_display=prot, discounts=disc)
    qval = compute_quarterly_threshold_validation(conn, context=ctx)
    bundle = {
        "as_of": ctx["as_of"].isoformat(),
        "protected_display": prot,
        "bed_kit_board": prot["bed_kit_board"],
        "kit_transfer_suggestions": prot["kit_transfer_suggestions"],
        "display_protected": prot["display_protected"],
        "doc5_discounts": disc,
        "doc5_redistribution": red,
        "quarterly_threshold_validation": qval,
    }
    winners = _build_doc5_winners_by_store(ctx, disc, own_store_id=own_store_id)
    return ctx, bundle, winners


@inventory_analysis_bp.route("/api/inventory-analysis/doc5-summary", methods=["GET"])
@auth_required("analisis_inventario")
def get_doc5_summary():
    """Devuelve resumen estructurado DOC 5 (display protegido, kit de camas, descuentos 14 pasos,
    redistribución y validación trimestral) respetando RBAC y aislamiento D3 por tienda."""
    conn = get_db()
    user = g.current_user
    hide_fin, own_sid = _doc5_visibility_flags(conn, user)

    store_filter = _parse_int_arg(request.args.get("store_id"))
    if store_filter is not None:
        check_store_scope(user, store_filter, conn=conn)
    effective_store_id = own_sid if own_sid is not None else store_filter
    as_of_date = _parse_as_of_arg(request.args.get("as_of"))

    ctx, bundle, winners_by_store = _compute_doc5_for_request(
        conn, as_of=as_of_date, own_store_id=effective_store_id
    )
    prot = bundle["protected_display"]
    disc = bundle["doc5_discounts"]
    red = bundle["doc5_redistribution"]

    scoped_stores = [
        {"id": int(s["id"]), "code": s["code"], "name": s["name"]}
        for s in ctx["stores"]
        if effective_store_id is None or int(s["id"]) == int(effective_store_id)
    ]

    # Serialización JSON segura (convertir claves tupla/int a string y acotar por tienda si aplica)
    beds_json = {
        str(sid): sz_map
        for sid, sz_map in (prot.get("beds_by_store_size") or {}).items()
        if effective_store_id is None or int(sid) == int(effective_store_id)
    }
    kit_board = [
        r
        for r in (prot.get("bed_kit_board") or [])
        if effective_store_id is None or int(r.get("store_id") or -1) == int(effective_store_id)
    ]
    kit_transfers = [
        r
        for r in (prot.get("kit_transfer_suggestions") or [])
        if effective_store_id is None
        or r.get("to_store_id") == int(effective_store_id)
        or r.get("from_store_id") == int(effective_store_id)
    ]
    display_prot = [
        r
        for r in (prot.get("display_protected") or [])
        if effective_store_id is None or int(r.get("store_id") or -1) == int(effective_store_id)
    ]
    slow_by_store_json = {
        str(sid): [_strip_doc5_row_for_json(r, hide_financials=hide_fin) for r in rows]
        for sid, rows in (red.get("slow_by_store") or {}).items()
        if effective_store_id is None or int(sid) == int(effective_store_id)
    }
    unex_rows = [
        _strip_doc5_row_for_json(r, hide_financials=hide_fin)
        for r in (red.get("unexhibited_warehouse") or [])
        if effective_store_id is None or r.get("ideal_store_id") in (None, int(effective_store_id))
    ]
    pairs_rows = [
        _strip_doc5_row_for_json(r, hide_financials=hide_fin)
        for r in (red.get("enter_exit_pairs") or [])
        if effective_store_id is None or int(r.get("store_id") or -1) == int(effective_store_id)
    ]
    inc_rows = [
        _strip_doc5_row_for_json(r, hide_financials=hide_fin)
        for r in (red.get("incoherent_orders") or [])
    ]

    disc_summary = dict(disc.get("summary") or {})
    if hide_fin:
        disc_summary.pop("below_cost_count", None)
    red_summary = dict(red.get("summary") or {})
    if hide_fin:
        red_summary.pop("incoherent_orders_cost", None)
    if effective_store_id is not None:
        red_summary["slow_total_rows"] = sum(len(v) for v in slow_by_store_json.values())
        red_summary["unexhibited_count"] = len(unex_rows)
        red_summary["enter_exit_pairs_count"] = len(pairs_rows)

    payload = {
        "as_of": bundle["as_of"],
        "stores": scoped_stores,
        "protected_display": {
            "beds_by_store_size": beds_json,
            "replenishment_policy": prot.get("replenishment_policy"),
            "summary": prot.get("summary") or {},
        },
        "bed_kit_board": kit_board,
        "kit_transfer_suggestions": kit_transfers,
        "display_protected": display_prot,
        "doc5_discounts": {
            "discounts_by_product": [_strip_doc5_row_for_json(r, hide_financials=hide_fin) for r in (disc.get("discounts_by_product") or [])],
            "new_in_evaluation": [_strip_doc5_row_for_json(r, hide_financials=hide_fin) for r in (disc.get("new_in_evaluation") or [])],
            "no_discount": [_strip_doc5_row_for_json(r, hide_financials=hide_fin) for r in (disc.get("no_discount") or [])],
            "top_with_excess": [_strip_doc5_row_for_json(r, hide_financials=hide_fin) for r in (disc.get("top_with_excess") or [])],
            "out_of_analysis": [_strip_doc5_row_for_json(r, hide_financials=hide_fin) for r in (disc.get("out_of_analysis") or [])],
            "summary": disc_summary,
        },
        "doc5_redistribution": {
            "slow_by_store": slow_by_store_json,
            "unexhibited_warehouse": unex_rows,
            "unexhibited_group_counts": red.get("unexhibited_group_counts") or {},
            "enter_exit_pairs": pairs_rows,
            "incoherent_orders": inc_rows,
            "feature_flags": red.get("feature_flags") or {},
            "summary": red_summary,
        },
        "winners_by_store": {str(sid): rows for sid, rows in winners_by_store.items()},
        "quarterly_threshold_validation": bundle["quarterly_threshold_validation"],
    }
    allow_keys = STORE_MANAGER_ALLOW_KEYS if user.get("role") == "gerente_tienda" else None
    return json_ok(payload, user, allow_keys=allow_keys)


@inventory_analysis_bp.route("/api/inventory-analysis/export-doc5-plan", methods=["GET"])
@auth_required("analisis_inventario")
def export_doc5_plan():
    """Exporta el libro Excel 'Plan de redistribución' (DOC 5 Sec. 9) en memoria respetando RBAC/D3."""
    conn = get_db()
    user = g.current_user
    hide_fin, own_sid = _doc5_visibility_flags(conn, user)

    store_filter = _parse_int_arg(request.args.get("store_id"))
    if store_filter is not None:
        check_store_scope(user, store_filter, conn=conn)
    effective_store_id = own_sid if own_sid is not None else store_filter
    as_of_date = _parse_as_of_arg(request.args.get("as_of"))

    ctx, bundle, winners_by_store = _compute_doc5_for_request(
        conn, as_of=as_of_date, own_store_id=effective_store_id
    )
    stream = export_doc5_redistribution_plan_to_excel(
        bundle,
        stores=ctx["stores"],
        winners_by_store=winners_by_store,
        hide_financials=hide_fin,
        own_store_id=effective_store_id,
    )
    fname = f"plan_redistribucion_doc5_{bundle['as_of']}.xlsx"
    return Response(
        stream.getvalue(),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@inventory_analysis_bp.route("/api/inventory-analysis/export-doc5-discounts", methods=["GET"])
@auth_required("analisis_inventario")
def export_doc5_discounts():
    """Exporta el libro Excel 'Descuentos sugeridos' (DOC 5 Sec. 9) en memoria respetando RBAC/D3."""
    conn = get_db()
    user = g.current_user
    hide_fin, _ = _doc5_visibility_flags(conn, user)
    as_of_date = _parse_as_of_arg(request.args.get("as_of"))

    bundle = compute_doc5_full_bundle(conn, as_of=as_of_date)
    stream = export_doc5_discounts_to_excel(bundle, hide_financials=hide_fin)
    fname = f"descuentos_sugeridos_doc5_{bundle['as_of']}.xlsx"
    return Response(
        stream.getvalue(),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )

