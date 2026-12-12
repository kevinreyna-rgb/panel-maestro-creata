"""Funciones de captura aprobadas (Etapa 5): importar PEDIDO DE STOCK, validar capacidad de
exhibición de tienda y editar set modular de un producto.

Reglas D3: contraseña personal + motivo de una línea en acciones protegidas, todo a `audit_log`
(inalterable), 403 a roles sin permiso y `gerente_tienda` únicamente sobre su propia tienda.
El archivo PEDIDO DE STOCK se procesa 100% en memoria (0 archivos en disco).
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, Iterable, List, Optional

from flask import Blueprint, current_app, g, request

from connectors.live_sync import DEMO_USERNAMES_SET
from connectors.stock_order_import import StockOrderFileError, parse_stock_order_file
from db import now_iso, today_iso
from engines.pipeline import recompute_products_incremental
from routes import auth_required, get_db, invalidate_caches, json_ok, trigger_recompute
from security import (
    AuthenticationFailedError,
    PermissionDeniedError,
    SecurityError,
    ValidationSecurityError,
    check_store_scope,
    is_system_owner,
    record_audit,
    record_bulk_audit,
    validate_reason,
    verify_personal_password,
)

capture_bp = Blueprint("capture_api", __name__)

STOCK_IMPORT_ROLES = frozenset({"direccion", "compras"})
CAPACITY_VALIDATE_ROLES = frozenset({"direccion", "gerente_comercial", "gerente_tienda"})
MODULAR_SET_ROLES = frozenset({"compras", "direccion"})

# Actores automáticos (no cuentan como "edición real" de un usuario)
_SYSTEM_ACTORS = frozenset(
    {"sistema", "seed_inicial", "live_sync", "cloud_startup", "mcp_repositorio", "lppt_readonly", "verificacion_ro"}
)
_IMPORT_PROTECTED_FIELDS = ("status", "allowed_formats_json", "is_top_manual")
SET_NUMBER_MAX_CHARS = 40
SET_ROLE_MAX_CHARS = 80
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def _require_roles_or_owner(user: Dict[str, Any], roles: Iterable[str]) -> None:
    if is_system_owner(user) or user.get("role") in set(roles):
        return
    raise PermissionDeniedError("Tu rol no tiene permiso para realizar esta acción.")


def _authorize_protected(user: Dict[str, Any], password: Optional[str], reason: Optional[str]) -> str:
    """Contraseña personal + motivo de una línea. Devuelve el motivo limpio."""
    if not verify_personal_password(user, password):
        raise AuthenticationFailedError("Contraseña personal incorrecta para confirmar esta acción.")
    return validate_reason(reason)


def _truthy(val: Any, default: bool = False) -> bool:
    if val is None or str(val).strip() == "":
        return default
    return str(val).strip().lower() in ("1", "true", "si", "sí", "yes", "on")


def _strict_int(val: Any, label: str) -> int:
    if isinstance(val, bool):
        raise ValidationSecurityError(f"Valor entero inválido para {label}.")
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        if not val.is_integer():
            raise ValidationSecurityError(f"Valor entero inválido para {label}.")
        return int(val)
    text = str(val).strip()
    if not re.fullmatch(r"-?\d+", text):
        raise ValidationSecurityError(f"Valor entero inválido para {label}.")
    return int(text)


# ---------------------------------------------------------------------------
# 1. Importar PEDIDO DE STOCK (dry_run / aplicar)
# ---------------------------------------------------------------------------

def _user_edited_product_ids(conn) -> set:
    skip = sorted(_SYSTEM_ACTORS | set(DEMO_USERNAMES_SET))
    ph_f = ",".join("?" for _ in _IMPORT_PROTECTED_FIELDS)
    ph_u = ",".join("?" for _ in skip)
    rows = conn.execute(
        f"""
        SELECT DISTINCT product_id
        FROM audit_log
        WHERE product_id IS NOT NULL
          AND entity_type = 'product'
          AND field_name IN ({ph_f})
          AND LOWER(username) NOT IN ({ph_u})
        """,
        (*_IMPORT_PROTECTED_FIELDS, *skip),
    ).fetchall()
    return {int(r[0]) for r in rows}


def _formats_list(raw: Any) -> List[str]:
    try:
        val = json.loads(raw or "[]")
    except Exception:
        return []
    return [str(x) for x in val] if isinstance(val, list) else []


@capture_bp.route("/api/config/import-stock-order", methods=["POST"])
@auth_required("configuracion")
def import_stock_order():
    conn = get_db()
    user = g.current_user
    _require_roles_or_owner(user, STOCK_IMPORT_ROLES)

    dry_run = _truthy(request.form.get("dry_run"), default=True)
    cleaned_reason = ""
    if not dry_run:
        cleaned_reason = _authorize_protected(user, request.form.get("password"), request.form.get("reason"))

    upload = request.files.get("file")
    if not upload:
        raise ValidationSecurityError("Selecciona un archivo (.xlsx o .csv).")
    try:
        parsed_file = parse_stock_order_file(upload.filename or "", upload.read())
    except StockOrderFileError as exc:
        raise ValidationSecurityError(str(exc))

    edited_pids = _user_edited_product_ids(conn)
    products: Dict[str, Dict[str, Any]] = {}
    for r in conn.execute(
        "SELECT id, sku, name, status, allowed_formats_json, is_top_manual FROM products WHERE archived = 0"
    ).fetchall():
        products[str(r["sku"]).strip().upper()] = dict(r)

    matched_pids: set = set()
    unmatched: List[str] = []
    unrecognized: List[Dict[str, Any]] = []
    plan: List[Dict[str, Any]] = []
    planned_pids: set = set()
    counters = {"not_sin_definir": 0, "user_edited": 0, "unchanged": 0, "duplicates": 0}

    for item in parsed_file["rows"]:
        prod = products.get(item["sku"].upper())
        if prod is None:
            if item["sku"] not in unmatched:
                unmatched.append(item["sku"])
            continue
        pid = int(prod["id"])
        if pid in matched_pids:
            counters["duplicates"] += 1
            continue
        matched_pids.add(pid)

        if not item["recognized"]:
            unrecognized.append({"row": item["row"], "sku": item["sku"], "raw_model": item["raw_model"]})
            continue
        if prod["status"] != "Sin definir":
            counters["not_sin_definir"] += 1
            continue
        if pid in edited_pids:
            counters["user_edited"] += 1
            continue

        parsed = item["parsed"]
        changes: Dict[str, Any] = {}
        new_status = parsed["status"]
        if new_status != prod["status"]:
            changes["status"] = new_status
        new_formats = list(parsed.get("formats") or [])
        if new_formats and new_formats != _formats_list(prod["allowed_formats_json"]):
            changes["allowed_formats_json"] = json.dumps(new_formats, ensure_ascii=False)
        if parsed.get("is_top_manual") == 1 and prod["is_top_manual"] != 1:
            changes["is_top_manual"] = 1
        if not changes:
            counters["unchanged"] += 1
            continue
        planned_pids.add(pid)
        plan.append(
            {
                "product": prod,
                "row": item["row"],
                "raw_model": item["raw_model"],
                "changes": changes,
                "to_status": changes.get("status", prod["status"]),
            }
        )

    by_status: Dict[str, int] = {}
    for p in plan:
        by_status[p["to_status"]] = by_status.get(p["to_status"], 0) + 1

    sample = [
        {
            "sku": p["product"]["sku"],
            "name": p["product"]["name"],
            "raw_model": p["raw_model"],
            "from": p["product"]["status"],
            "to": p["to_status"],
            "from_status": p["product"]["status"],
            "to_status": p["to_status"],
            "status": p["to_status"],
            "allowed_formats": json.loads(p["changes"]["allowed_formats_json"])
            if "allowed_formats_json" in p["changes"]
            else _formats_list(p["product"]["allowed_formats_json"]),
            "is_top_manual": p["changes"].get("is_top_manual", p["product"]["is_top_manual"]),
        }
        for p in plan[:20]
    ]
    summary = {
        "ok": True,
        "dry_run": dry_run,
        "rows_read": parsed_file["rows_read"],
        "matched": len(matched_pids),
        "would_update": len(plan),
        "unmatched_skus": unmatched[:50],
        "unmatched_count": len(unmatched),
        "unrecognized": unrecognized[:50],
        "unrecognized_count": len(unrecognized),
        "skipped_not_sin_definir": counters["not_sin_definir"],
        "skipped_user_edited": counters["user_edited"],
        "unchanged": counters["unchanged"],
        "duplicates_ignored": counters["duplicates"],
        "by_status": by_status,
        "sample": sample,
    }
    if dry_run:
        return json_ok(summary, user)

    today = today_iso()
    audit_entries: List[Dict[str, Any]] = []
    for p in plan:
        prod = p["product"]
        pid = int(prod["id"])
        ch = p["changes"]
        sets = [f"{col} = ?" for col in ch]
        params: List[Any] = list(ch.values())
        new_status = ch.get("status")
        if new_status == "Prueba":
            sets.append("trial_start_date = COALESCE(trial_start_date, ?)")
            params.append(today)
        elif new_status == "Rezagado":
            sets.append("rezagado_start_date = COALESCE(rezagado_start_date, ?)")
            params.append(today)
        elif new_status == "Baja":
            sets.append("baja_date = COALESCE(baja_date, ?)")
            params.append(today)
        conn.execute(f"UPDATE products SET {', '.join(sets)} WHERE id = ?", params + [pid])
        for col, new_val in ch.items():
            audit_entries.append(
                {
                    "entity_type": "product",
                    "entity_id": pid,
                    "product_id": pid,
                    "field_name": col,
                    "old_value": prod[col],
                    "new_value": new_val,
                }
            )

    batch_group_id = None
    if audit_entries:
        batch_group_id, _ = record_bulk_audit(
            conn,
            user=user,
            entries=audit_entries,
            reason=f"Importar PEDIDO DE STOCK: {cleaned_reason}",
        )
    conn.commit()
    if plan:
        trigger_recompute(conn)
    invalidate_caches()
    summary["updated"] = len(plan)
    summary["batch_group_id"] = batch_group_id
    return json_ok(summary, user)


# ---------------------------------------------------------------------------
# 2. Validar capacidad de exhibición por tienda y categoría
# ---------------------------------------------------------------------------

@capture_bp.route("/api/stores/capacity/validate", methods=["POST"])
@auth_required("tiendas")
def validate_store_capacity():
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    _require_roles_or_owner(user, CAPACITY_VALIDATE_ROLES)

    store_id_raw = data.get("store_id")
    if store_id_raw is None and user.get("role") == "gerente_tienda":
        store_id_raw = user.get("store_id")
    category = str(data.get("category") or "").strip()
    if store_id_raw is None or not category:
        raise ValidationSecurityError("Falta la tienda o la categoría a validar.")
    store_id = _strict_int(store_id_raw, "store_id")
    # gerente_tienda solo opera sobre su propia tienda (403 en cualquier otra)
    check_store_scope(user, store_id)

    row = conn.execute(
        "SELECT id, capacity_pieces, validated_by, validated_at FROM store_capacities WHERE store_id = ? AND category = ?",
        (store_id, category),
    ).fetchone()
    if not row:
        raise SecurityError("No existe capacidad registrada para esa tienda y categoría.", 404, "not_found")

    old_cap = int(row["capacity_pieces"] or 0)
    new_cap = old_cap
    if data.get("capacity_pieces") is not None and str(data.get("capacity_pieces")).strip() != "":
        new_cap = _strict_int(data.get("capacity_pieces"), "capacity_pieces")
        if new_cap < 0:
            raise ValidationSecurityError("La capacidad en piezas no puede ser negativa.")
    changed = new_cap != old_cap

    if changed:
        cleaned_reason = _authorize_protected(user, data.get("password"), data.get("reason"))
    else:
        cleaned_reason = validate_reason(data.get("reason")) if str(data.get("reason") or "").strip() else ""

    now = now_iso()
    username = user.get("username")
    if changed:
        conn.execute(
            """
            UPDATE store_capacities
            SET capacity_pieces = ?, validated_by = ?, validated_at = ?, updated_by = ?, updated_at = ?
            WHERE id = ?
            """,
            (new_cap, username, now, username, now, int(row["id"])),
        )
    else:
        conn.execute(
            "UPDATE store_capacities SET validated_by = ?, validated_at = ? WHERE id = ?",
            (username, now, int(row["id"])),
        )
    audit_label = f"{store_id}:{category}"
    if changed:
        record_audit(
            conn,
            user=user,
            entity_type="store_capacity",
            entity_id=int(row["id"]),
            field_name="capacity_pieces",
            old_value=old_cap,
            new_value=new_cap,
            reason=f"{audit_label} — {cleaned_reason}",
        )
    record_audit(
        conn,
        user=user,
        entity_type="store_capacity",
        entity_id=int(row["id"]),
        field_name="capacity_validated",
        old_value=f"{row['validated_by'] or ''} {row['validated_at'] or ''}".strip(),
        new_value=f"{username} {now}",
        reason=f"{audit_label} — {cleaned_reason}" if cleaned_reason else audit_label,
    )
    conn.commit()
    if changed:
        trigger_recompute(conn)
    invalidate_caches()
    return json_ok(
        {
            "ok": True,
            "store_id": store_id,
            "category": category,
            "capacity_pieces": new_cap,
            "previous_capacity_pieces": old_cap,
            "changed": changed,
            "validated_by": username,
            "validated_at": now,
        },
        user,
    )


# ---------------------------------------------------------------------------
# 3. Set modular de un producto
# ---------------------------------------------------------------------------

def _clean_set_text(val: Any, label: str, max_chars: int) -> Optional[str]:
    if val is None:
        return None
    text = str(val)
    if _CONTROL_CHARS_RE.search(text):
        raise ValidationSecurityError(f"{label} no puede contener saltos de línea ni caracteres de control.")
    text = " ".join(text.split())
    if len(text) > max_chars:
        raise ValidationSecurityError(f"{label} no puede exceder {max_chars} caracteres.")
    return text or None


@capture_bp.route("/api/products/<int:product_id>/set", methods=["POST"])
@auth_required("panel_maestro")
def save_product_set(product_id: int):
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    _require_roles_or_owner(user, MODULAR_SET_ROLES)
    cleaned_reason = _authorize_protected(user, data.get("password"), data.get("reason"))

    prod = conn.execute(
        "SELECT id, set_number, set_role, set_qty_per_set, is_modular FROM products WHERE id = ? AND archived = 0",
        (product_id,),
    ).fetchone()
    if not prod:
        raise SecurityError("Producto no encontrado.", 404, "not_found")

    new_vals: Dict[str, Any] = {}
    if "set_number" in data:
        new_vals["set_number"] = _clean_set_text(data.get("set_number"), "El número de set", SET_NUMBER_MAX_CHARS)
    if "set_role" in data:
        new_vals["set_role"] = _clean_set_text(data.get("set_role"), "La pieza del set", SET_ROLE_MAX_CHARS)
    if "set_qty_per_set" in data:
        qty = _strict_int(data.get("set_qty_per_set"), "set_qty_per_set")
        if qty < 1:
            raise ValidationSecurityError("La cantidad por set debe ser un entero mayor o igual a 1.")
        new_vals["set_qty_per_set"] = qty
    if "is_modular" in data:
        new_vals["is_modular"] = 1 if _truthy(data.get("is_modular")) else 0

    changes = {k: v for k, v in new_vals.items() if v != prod[k]}
    if changes:
        conn.execute(
            f"UPDATE products SET {', '.join(f'{c} = ?' for c in changes)} WHERE id = ?",
            list(changes.values()) + [product_id],
        )
        record_bulk_audit(
            conn,
            user=user,
            entries=[
                {
                    "entity_type": "product",
                    "entity_id": product_id,
                    "product_id": product_id,
                    "field_name": col,
                    "old_value": prod[col],
                    "new_value": val,
                }
                for col, val in changes.items()
            ],
            reason=cleaned_reason,
        )
        # Membresías de set (tabla `product_set_memberships`) coherentes con `products`
        cur = conn.execute(
            "SELECT set_number, set_role, set_qty_per_set FROM products WHERE id = ?", (product_id,)
        ).fetchone()
        if "set_number" in changes and prod["set_number"]:
            conn.execute(
                "DELETE FROM product_set_memberships WHERE product_id = ? AND set_number = ?",
                (product_id, prod["set_number"]),
            )
        if cur["set_number"]:
            conn.execute(
                """
                INSERT INTO product_set_memberships (set_number, product_id, role, qty_per_set)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(set_number, product_id) DO UPDATE SET
                    role = excluded.role, qty_per_set = excluded.qty_per_set
                """,
                (cur["set_number"], product_id, cur["set_role"] or "", int(cur["set_qty_per_set"] or 1)),
            )
        conn.commit()
        recompute_products_incremental(
            conn,
            {product_id},
            schedule_full_bg=not current_app.config.get("TESTING", False),
        )
        invalidate_caches()

    final = conn.execute(
        "SELECT set_number, set_role, set_qty_per_set, is_modular FROM products WHERE id = ?", (product_id,)
    ).fetchone()
    return json_ok(
        {
            "ok": True,
            "product_id": product_id,
            "changed": sorted(changes.keys()),
            "set_number": final["set_number"],
            "set_role": final["set_role"],
            "set_qty_per_set": int(final["set_qty_per_set"] or 1),
            "is_modular": bool(final["is_modular"]),
        },
        user,
    )
