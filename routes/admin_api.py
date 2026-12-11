"""Rutas de Configuración, Parámetros, Permisos, Bitácora inalterable, Carga masiva,
Certificaciones y Log de modo sandbox Odoo 19.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, List

from flask import Blueprint, Response, current_app, g, request, send_file

from connectors.live_sync import get_connections_status, sync_all_sources
from connectors.odoo_adapter import get_odoo_adapter
from db import now_iso, parse_param_value, set_param_value
from routes import auth_required, cached_json_ok, get_db, invalidate_caches, json_ok, trigger_recompute
from security import (
    AuthenticationFailedError,
    PermissionDeniedError,
    ROLE_LABELS,
    ROLES,
    ValidationSecurityError,
    authorize_action,
    authorize_field_edit,
    get_user_by_id,
    hash_password,
    record_audit,
    record_bulk_audit,
    validate_reason,
    verify_personal_password,
)
from services.excel_service import (
    export_audit_log_to_csv,
    export_audit_log_to_excel,
    parse_master_data_excel,
)
from services.github_photos import get_photo_index

admin_bp = Blueprint("admin_api", __name__)


def _required_cert_fields_for_product(row: Dict[str, Any]) -> List[str]:
    """Determina qué campos críticos faltan o no están certificados en un producto."""
    try:
        cert_map = json.loads(row.get("certified_fields_json") or "{}")
        if not isinstance(cert_map, dict):
            cert_map = {}
    except Exception:
        cert_map = {}

    missing: List[str] = []
    checks = [
        ("cost", "Costo de proveedor", row.get("cost") is not None and float(row.get("cost") or 0) > 1),
        ("list_price", "Precio de lista", row.get("list_price") is not None and float(row.get("list_price") or 0) > 0),
        ("cbm", "Volumen (CBM)", row.get("cbm") is not None and float(row.get("cbm") or 0) > 0),
        ("production_days", "Días de producción", row.get("production_days") is not None and int(row.get("production_days") or 0) > 0),
        ("status", "Estatus", (row.get("status") or "") not in ("", "Sin definir")),
    ]
    for fkey, flabel, has_val in checks:
        if not has_val:
            missing.append(f"{flabel} (faltante)")
        elif not cert_map.get(fkey):
            missing.append(f"{flabel} (sin certificar)")
    return missing


# ---------------------------------------------------------------------------
# Parámetros del sistema (solo Dirección edita; con vista previa antes de guardar)
# ---------------------------------------------------------------------------

@admin_bp.route("/api/config/parameters", methods=["GET"])
@auth_required("configuracion")
def get_parameters():
    conn = get_db()
    user = g.current_user

    def _build():
        rows = conn.execute(
            "SELECT * FROM parameters ORDER BY param_key, scope_type, scope_value"
        ).fetchall()
        params_out = []
        for r in rows:
            parsed = parse_param_value(r["value_text"], r["value_type"])
            params_out.append(
                {
                    "id": r["id"],
                    "key": r["param_key"],
                    "param_key": r["param_key"],
                    "scope_type": r["scope_type"],
                    "scope_value": r["scope_value"],
                    "value": r["value_text"] if r["value_type"] == "json" else parsed,
                    "value_text": r["value_text"],
                    "value_type": r["value_type"],
                    "label": r["label"],
                    "description": r["description"],
                    "unit": r["unit"],
                    "editable_by": r["editable_by"],
                    "can_edit": user["role"] == "direccion",
                    "updated_by": r["updated_by"],
                    "updated_at": r["updated_at"],
                }
            )
        return {"parameters": params_out}

    return cached_json_ok("config_parameters", _build, user, conn=conn)


@admin_bp.route("/api/config/parameters/preview", methods=["POST"])
@auth_required("configuracion")
def preview_parameter():
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    key = (data.get("key") or data.get("param_key") or "").strip()
    scope_type = (data.get("scope_type") or "global").strip()
    scope_value = (data.get("scope_value") or "*").strip() or "*"
    new_value = data.get("new_value")

    if not key:
        raise ValidationSecurityError("Falta la clave del parámetro.")

    from engines.pipeline import preview_parameter_change

    preview = preview_parameter_change(
        conn,
        key,
        new_value,
        scope_type=scope_type,
        scope_value=scope_value,
    )
    preview["affected_products"] = preview.get("total_products_impacted", 0)
    return json_ok(preview, user)


@admin_bp.route("/api/config/parameters/update", methods=["POST"])
@auth_required("configuracion")
def update_parameter():
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    key = (data.get("key") or data.get("param_key") or "").strip()
    scope_type = (data.get("scope_type") or "global").strip()
    scope_value = (data.get("scope_value") or "*").strip() or "*"
    new_value = data.get("new_value")

    if not key:
        raise ValidationSecurityError("Falta la clave del parámetro.")

    auth_info = authorize_field_edit(
        conn,
        user,
        "parameters",
        password=data.get("password"),
        reason=data.get("reason"),
    )

    res = set_param_value(
        conn,
        key,
        new_value,
        scope_type=scope_type,
        scope_value=scope_value,
        updated_by=user["username"],
    )
    record_audit(
        conn,
        user=user,
        entity_type="parameter",
        entity_id=res["id"],
        field_name=f"{key}[{scope_type}:{scope_value}]",
        old_value=res["old_value"],
        new_value=res["new_value"],
        reason=auth_info["reason"],
        on_behalf_of=auth_info["on_behalf_of"],
    )
    conn.commit()
    recompute_summary = trigger_recompute(conn)
    return json_ok(
        {
            "ok": True,
            "parameter": {
                "key": key,
                "scope_type": scope_type,
                "scope_value": scope_value,
                "old_value": res["old_value"],
                "new_value": res["new_value"],
            },
            "recompute": recompute_summary,
        },
        user,
    )


# ---------------------------------------------------------------------------
# Usuarios, roles y suplentes
# ---------------------------------------------------------------------------

@admin_bp.route("/api/config/users", methods=["GET"])
@auth_required("configuracion")
def list_users():
    conn = get_db()
    user = g.current_user
    rows = conn.execute(
        """
        SELECT u.id, u.username, u.full_name, u.email, u.role, u.store_id, u.active, u.created_at,
               s.code AS store_code, s.name AS store_name
        FROM users u
        LEFT JOIN stores s ON s.id = u.store_id
        ORDER BY u.id
        """
    ).fetchall()
    users_out = []
    for r in rows:
        d = dict(r)
        d["role_label"] = ROLE_LABELS.get(d["role"], d["role"])
        d["active"] = bool(d["active"])
        users_out.append(d)
    return json_ok({"users": users_out, "roles": [{"key": k, "label": ROLE_LABELS[k]} for k in ROLES]}, user)


@admin_bp.route("/api/config/users", methods=["POST"])
@auth_required("configuracion")
def save_user():
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}

    auth_info = authorize_action(
        conn,
        user,
        "admin_manage_users",
        password=data.get("password"),
        reason=data.get("reason"),
    )

    target_id = data.get("id")
    username = (data.get("username") or "").strip()
    full_name = (data.get("full_name") or "").strip()
    email = (data.get("email") or "").strip()
    role = (data.get("role") or "").strip()
    store_id = data.get("store_id")
    has_active = "active" in data
    active_input = 1 if data.get("active", True) else 0
    new_password = data.get("new_password") or data.get("user_password")

    if role and role not in ROLES:
        raise ValidationSecurityError(f"Rol no válido: {role}")
    if role == "gerente_tienda" and not store_id:
        raise ValidationSecurityError("El rol Gerente de tienda requiere asignar una tienda.")

    if target_id:
        existing = get_user_by_id(conn, int(target_id))
        if not existing:
            raise ValidationSecurityError("Usuario no encontrado.")
        new_role = role or existing["role"]
        new_full_name = full_name or existing["full_name"]
        new_email = email if "email" in data else existing["email"]
        new_store_id = store_id if "store_id" in data else existing["store_id"]
        new_active = active_input if has_active else int(existing.get("active", 1))
        if new_role != "gerente_tienda" and new_role != "asesor_ventas":
            new_store_id = None

        conn.execute(
            """
            UPDATE users
            SET full_name = ?, email = ?, role = ?, store_id = ?, active = ?
            WHERE id = ?
            """,
            (new_full_name, new_email, new_role, new_store_id, new_active, int(target_id)),
        )
        if new_password:
            conn.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (hash_password(str(new_password)), int(target_id)),
            )
        record_audit(
            conn,
            user=user,
            entity_type="user",
            entity_id=int(target_id),
            field_name="user_update",
            old_value=f"role={existing['role']},active={existing['active']},store={existing['store_id']}",
            new_value=f"role={new_role},active={new_active},store={new_store_id}",
            reason=auth_info["reason"],
            on_behalf_of=auth_info["on_behalf_of"],
        )
        conn.commit()
        invalidate_caches()
        return json_ok({"ok": True, "id": int(target_id)}, user)

    if not username or not full_name or not role or not new_password:
        raise ValidationSecurityError("Faltan campos obligatorios para crear usuario: username, full_name, role, new_password.")

    try:
        cur = conn.execute(
            """
            INSERT INTO users (username, full_name, email, role, store_id, password_hash, active, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                username,
                full_name,
                email,
                role,
                int(store_id) if store_id else None,
                hash_password(str(new_password)),
                active_input,
                now_iso(),
            ),
        )
    except sqlite3.IntegrityError:
        raise ValidationSecurityError(f"El usuario '{username}' ya existe.")
    new_id = int(cur.lastrowid)
    record_audit(
        conn,
        user=user,
        entity_type="user",
        entity_id=new_id,
        field_name="user_create",
        old_value="",
        new_value=f"{username} ({role})",
        reason=auth_info["reason"],
        on_behalf_of=auth_info["on_behalf_of"],
    )
    conn.commit()
    invalidate_caches()
    return json_ok({"ok": True, "id": new_id, "username": username, "role": role}, user, status=201)


@admin_bp.route("/api/config/delegates", methods=["GET"])
@auth_required("configuracion")
def list_config_delegates():
    conn = get_db()
    user = g.current_user
    rows = conn.execute(
        """
        SELECT d.*,
               u1.username AS delegator_username, u1.full_name AS delegator_name, u1.role AS delegator_role,
               u2.username AS delegate_username, u2.full_name AS delegate_name, u2.role AS delegate_role
        FROM approval_delegates d
        JOIN users u1 ON u1.id = d.delegator_user_id
        JOIN users u2 ON u2.id = d.delegate_user_id
        ORDER BY d.active DESC, d.start_date DESC, d.id DESC
        """
    ).fetchall()
    return json_ok({"delegates": [dict(r) for r in rows]}, user)


@admin_bp.route("/api/config/delegates", methods=["POST"])
@auth_required("configuracion")
def save_config_delegate():
    from routes.auth_api import save_auth_delegate

    return save_auth_delegate()


# ---------------------------------------------------------------------------
# Bitácora 100% inalterable (solo lectura + filtros + exportación CSV/Excel)
# ---------------------------------------------------------------------------

@admin_bp.route("/api/config/audit-log", methods=["GET"])
@auth_required("configuracion")
def get_audit_log():
    conn = get_db()
    user = g.current_user

    product_id = request.args.get("product_id", "").strip()
    username = request.args.get("username", "").strip()
    field = request.args.get("field", "").strip()
    date_from = request.args.get("date_from", "").strip()
    date_to = request.args.get("date_to", "").strip()
    fmt = request.args.get("format", "json").strip().lower()
    try:
        raw_limit = int(request.args.get("limit", "500") or 500)
    except ValueError:
        raw_limit = 500
    limit = max(1, min(raw_limit, 2000))

    clauses = ["1=1"]
    params: List[Any] = []
    if product_id:
        if product_id.isdigit():
            clauses.append("a.product_id = ?")
            params.append(int(product_id))
        else:
            clauses.append("(LOWER(COALESCE(p.sku, '')) LIKE ? OR LOWER(COALESCE(p.name, '')) LIKE ?)")
            like = f"%{product_id.lower()}%"
            params.extend([like, like])
    if username:
        clauses.append("LOWER(a.username) LIKE ?")
        params.append(f"%{username.lower()}%")
    if field:
        clauses.append("LOWER(a.field_name) LIKE ?")
        params.append(f"%{field.lower()}%")
    if date_from:
        clauses.append("substr(a.created_at, 1, 10) >= ?")
        params.append(date_from)
    if date_to:
        clauses.append("substr(a.created_at, 1, 10) <= ?")
        params.append(date_to)

    sql = f"""
        SELECT a.*, p.sku AS product_sku, p.name AS product_name
        FROM audit_log a
        LEFT JOIN products p ON p.id = a.product_id
        WHERE {' AND '.join(clauses)}
        ORDER BY a.id DESC
        LIMIT ?
    """
    params.append(limit)
    rows = conn.execute(sql, params).fetchall()

    entries = []
    for r in rows:
        entries.append(
            {
                "id": r["id"],
                "created_at": r["created_at"],
                "username": r["username"],
                "role": r["user_role"],
                "acted_as_delegate_for": r["on_behalf_of"] or "",
                "on_behalf_of": r["on_behalf_of"],
                "entity_type": r["entity_type"],
                "entity_id": r["entity_id"],
                "product_id": r["product_id"],
                "product_sku": r["product_sku"] or "",
                "sku": r["product_sku"] or "",
                "product_name": r["product_name"] or "",
                "field": r["field_name"],
                "field_name": r["field_name"],
                "old_value": r["old_value"],
                "new_value": r["new_value"],
                "reason": r["reason"],
                "batch_group_id": r["batch_group_id"],
                "action_type": r["entity_type"],
            }
        )

    if fmt == "csv":
        csv_text = export_audit_log_to_csv(entries)
        return Response(
            csv_text,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=bitacora_panel_maestro.csv"},
        )
    if fmt in ("xlsx", "excel"):
        xlsx_stream = export_audit_log_to_excel(entries)
        return send_file(
            xlsx_stream,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            as_attachment=True,
            download_name="bitacora_panel_maestro.xlsx",
        )

    return json_ok({"logs": entries, "entries": entries, "total": len(entries)}, user)


# ---------------------------------------------------------------------------
# Carga masiva desde Excel (.xlsx)
# ---------------------------------------------------------------------------

@admin_bp.route("/api/config/import-excel", methods=["POST"])
@auth_required("configuracion")
def import_excel():
    conn = get_db()
    user = g.current_user
    password = request.form.get("password")
    reason = request.form.get("reason")
    upload = request.files.get("file")

    auth_info = authorize_action(
        conn,
        user,
        "import_excel",
        password=password,
        reason=reason,
    )

    if not upload:
        raise ValidationSecurityError("Selecciona un archivo Excel (.xlsx).")
    file_bytes = upload.read()
    if not file_bytes:
        raise ValidationSecurityError("El archivo Excel está vacío.")

    parsed = parse_master_data_excel(file_bytes)
    if parsed["errors"] and not parsed["rows"]:
        return json_ok({"ok": False, "updated": 0, "errors": parsed["errors"]}, user, status=400)

    editable_col_map = {
        "name": "name",
        "model": "model_name",
        "category": "category",
        "subcategory": "catalog_subcategory",
        "list_price": "list_price",
        "supplier_cost": "cost",
        "cbm": "cbm",
        "lead_time_days": "production_days",
        "min_order_qty": "min_order_qty",
        "order_multiple": "order_multiple",
        "status": "status",
        "set_code": "set_number",
    }

    updated_count = 0
    audit_entries: List[Dict[str, Any]] = []
    row_errors = list(parsed["errors"])

    for item in parsed["rows"]:
        sku = item["sku"]
        prod = conn.execute(
            "SELECT * FROM products WHERE LOWER(sku) = LOWER(?)", (sku,)
        ).fetchone()
        if not prod:
            row_errors.append({"row": item.get("_row_num"), "sku": sku, "error": "Clave no encontrada en el catálogo."})
            continue

        prod_dict = dict(prod)
        updates: Dict[str, Any] = {}
        for src_key, db_col in editable_col_map.items():
            if src_key in item and item[src_key] is not None:
                if str(prod_dict.get(db_col)) != str(item[src_key]):
                    updates[db_col] = item[src_key]

        if not updates:
            continue

        set_clause = ", ".join(f"{col} = ?" for col in updates)
        conn.execute(
            f"UPDATE products SET {set_clause} WHERE id = ?",
            list(updates.values()) + [prod_dict["id"]],
        )
        updated_count += 1
        for col, new_val in updates.items():
            audit_entries.append(
                {
                    "entity_type": "product",
                    "entity_id": prod_dict["id"],
                    "product_id": prod_dict["id"],
                    "field_name": col,
                    "old_value": prod_dict.get(col),
                    "new_value": new_val,
                }
            )

    if audit_entries:
        record_bulk_audit(
            conn,
            user=user,
            entries=audit_entries,
            reason=f"Carga masiva Excel: {auth_info['reason']}",
            on_behalf_of=auth_info["on_behalf_of"],
        )
    conn.commit()
    if updated_count:
        trigger_recompute(conn)

    return json_ok(
        {
            "ok": True,
            "updated": updated_count,
            "imported": updated_count,
            "errors": row_errors,
            "headers_found": parsed["headers_found"],
        },
        user,
    )


# ---------------------------------------------------------------------------
# Bandeja de Datos pendientes / Sin certificar
# ---------------------------------------------------------------------------

@admin_bp.route("/api/config/certifications", methods=["GET"])
@auth_required("configuracion")
def get_certifications():
    conn = get_db()
    user = g.current_user

    def _build():
        rows = conn.execute(
            """
            SELECT p.id, p.sku, p.name, p.category, p.status, p.cost, p.list_price,
                   p.cbm, p.production_days, p.certified_fields_json, s.name AS supplier_name
            FROM products p
            JOIN suppliers s ON s.id = p.supplier_id
            WHERE p.archived = 0
            ORDER BY p.name
            """
        ).fetchall()

        items = []
        certified_products = 0
        for r in rows:
            d = dict(r)
            missing = _required_cert_fields_for_product(d)
            if not missing:
                certified_products += 1
                continue
            items.append(
                {
                    "id": d["id"],
                    "product_id": d["id"],
                    "sku": d["sku"],
                    "name": d["name"],
                    "product_name": d["name"],
                    "category": d["category"],
                    "supplier_name": d["supplier_name"],
                    "status": d["status"],
                    "missing_fields": missing,
                    "uncertified_fields": missing,
                }
            )

        total = len(rows)
        pct = round((certified_products / total) * 100.0, 1) if total else 100.0
        return {
            "items": items,
            "pending": items,
            "total_products": total,
            "certified_products": certified_products,
            "certified_pct": pct,
        }

    return cached_json_ok("config_certifications", _build, user, conn=conn)


@admin_bp.route("/api/config/certifications/certify", methods=["POST"])
@auth_required("configuracion")
def certify_product():
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    product_id = data.get("product_id")
    if not product_id:
        raise ValidationSecurityError("Falta el identificador del producto.")

    auth_info = authorize_field_edit(
        conn,
        user,
        "product_certify",
        password=data.get("password"),
        reason=data.get("reason"),
    )

    prod = conn.execute("SELECT * FROM products WHERE id = ?", (int(product_id),)).fetchone()
    if not prod:
        raise ValidationSecurityError("Producto no encontrado.")
    prod_dict = dict(prod)

    try:
        cert_map = json.loads(prod_dict.get("certified_fields_json") or "{}")
        if not isinstance(cert_map, dict):
            cert_map = {}
    except Exception:
        cert_map = {}

    fields_input = data.get("fields")
    now = now_iso()
    cert_stamp = {"by": user["username"], "at": now}

    # Soporta tanto dict { campo: nuevo_valor } como lista ["cost", ...] o vacío (certifica todos los presentes)
    db_updates: Dict[str, Any] = {}
    if isinstance(fields_input, dict):
        field_alias = {
            "supplier_cost": "cost",
            "cost": "cost",
            "list_price": "list_price",
            "cbm": "cbm",
            "production_days": "production_days",
            "status": "status",
        }
        for k, v in fields_input.items():
            db_col = field_alias.get(k)
            if db_col and v is not None and str(v).strip() != "":
                db_updates[db_col] = v
                cert_map[db_col] = cert_stamp
    else:
        # Certifica todos los campos críticos que ya tengan valor válido
        for fkey in ("cost", "list_price", "cbm", "production_days", "status"):
            val = prod_dict.get(fkey)
            if fkey == "cost" and (val is None or float(val or 0) <= 1):
                continue
            if fkey in ("list_price", "cbm", "production_days") and (val is None or float(val or 0) <= 0):
                continue
            if fkey == "status" and (not val or val == "Sin definir"):
                continue
            cert_map[fkey] = cert_stamp

    if db_updates:
        set_clause = ", ".join(f"{col} = ?" for col in db_updates)
        conn.execute(
            f"UPDATE products SET {set_clause}, certified_fields_json = ? WHERE id = ?",
            list(db_updates.values()) + [json.dumps(cert_map, ensure_ascii=False), int(product_id)],
        )
    else:
        conn.execute(
            "UPDATE products SET certified_fields_json = ? WHERE id = ?",
            (json.dumps(cert_map, ensure_ascii=False), int(product_id)),
        )

    record_audit(
        conn,
        user=user,
        entity_type="product",
        entity_id=int(product_id),
        product_id=int(product_id),
        field_name="certified_fields_json",
        old_value=prod_dict.get("certified_fields_json"),
        new_value=cert_map,
        reason=auth_info["reason"],
        on_behalf_of=auth_info["on_behalf_of"],
    )
    conn.commit()
    trigger_recompute(conn)

    return json_ok({"ok": True, "product_id": int(product_id), "certified_fields": cert_map}, user)


# ---------------------------------------------------------------------------
# Estado de modo sandbox Odoo 19 y sincronización de fotos GitHub
# ---------------------------------------------------------------------------

@admin_bp.route("/api/sandbox/odoo-log", methods=["GET"])
@auth_required("configuracion")
def get_sandbox_odoo_log():
    conn = get_db()
    user = g.current_user
    rows = conn.execute(
        "SELECT * FROM sandbox_odoo_documents ORDER BY id DESC LIMIT 200"
    ).fetchall()

    docs = []
    for r in rows:
        try:
            payload = json.loads(r["payload_json"])
        except Exception:
            payload = r["payload_json"]
        docs.append(
            {
                "id": r["id"],
                "doc_type": r["doc_type"],
                "type": r["doc_type"],
                "ref": r["external_ref"],
                "external_ref": r["external_ref"],
                "status": r["status"],
                "summary": r["summary"],
                "payload": payload,
                "username": r["created_by"],
                "created_by": r["created_by"],
                "on_behalf_of": r["on_behalf_of"],
                "created_at": r["created_at"],
            }
        )

    photo_status = get_photo_index().get_status()
    odoo_status = get_odoo_adapter().get_status(conn)
    conn_status = get_connections_status(conn)
    return json_ok(
        {
            "sandbox_mode": odoo_status["is_sandbox"],
            "odoo_status": odoo_status,
            "docs": docs,
            "connections_status": conn_status,
            "photos_sync": {
                "repo": photo_status["repo"],
                "indexed_count": photo_status["indexed_files"],
                "indexed_files": photo_status["indexed_files"],
                "indexed_keys": photo_status["indexed_keys"],
                "keys_with_finish": photo_status["keys_with_finish"],
                "local_indexed_files": photo_status.get("local_indexed_files", 0),
                "local_indexed_skus": photo_status.get("local_indexed_skus", 0),
                "local_last_scan_at": photo_status.get("local_last_scan_at"),
                "last_sync_at": photo_status["last_sync_at"],
                "last_error": photo_status["last_error"],
            },
        },
        user,
    )


# ---------------------------------------------------------------------------
# Conexiones externas 100% SOLO LECTURA y extracción en vivo
# ---------------------------------------------------------------------------

SYNC_EXTRACT_ROLES = {"direccion", "compras", "administrador"}


@admin_bp.route("/api/sync/status", methods=["GET"])
@auth_required()
def get_sync_status():
    """Devuelve el estado de todas las fuentes externas de solo lectura (sin exponer secretos)."""
    conn = get_db()
    user = g.current_user
    photo_st = get_photo_index().get_status()
    extra = (photo_st.get("last_sync_at"), photo_st.get("local_last_scan_at"), photo_st.get("indexed_files"), photo_st.get("local_indexed_files"))
    return cached_json_ok(
        "sync_status",
        lambda: get_connections_status(conn),
        user,
        conn=conn,
        extra_stamp=extra,
    )


@admin_bp.route("/api/sync/extract", methods=["POST"])
@auth_required("configuracion")
def run_live_extract():
    """Ejecuta extracción 100% SOLO LECTURA desde SMueblería, LPPT y fotos hacia la BD local."""
    conn = get_db()
    user = g.current_user
    if user["role"] not in SYNC_EXTRACT_ROLES:
        raise PermissionDeniedError(
            "Solo Dirección, Compras o Administrador pueden ejecutar la extracción de datos en vivo."
        )

    data = request.get_json(silent=True) or {}
    include_local = bool(data.get("include_local_photos", True))
    include_github = bool(data.get("include_github_photos", True))

    db_path = current_app.config.get("DB_PATH")
    summary = sync_all_sources(
        db_path=db_path,
        triggered_by=user["username"],
        include_local_photos=include_local,
        include_github_photos=include_github,
    )

    recompute_info = trigger_recompute(conn)
    record_audit(
        conn,
        user=user,
        entity_type="live_sync",
        entity_id=summary.get("sync_run_id"),
        field_name="readonly_extract",
        old_value="",
        new_value=f"status={summary.get('status')}, active_products={summary.get('active_products_in_db', 0)}",
        reason="Extracción de datos en vivo (100% solo lectura hacia sistemas externos)",
    )
    conn.commit()

    return json_ok(
        {
            "ok": summary.get("status") != "error",
            "readonly_external_extraction": True,
            "external_writes_allowed": False,
            "summary": summary,
            "recomputed_products": len(recompute_info.get("panel_rows") or []),
            "connections_status": get_connections_status(conn),
        },
        user,
    )


# ---------------------------------------------------------------------------
# Catálogos controlados: Características, Subcategorías de Top,
# Excepciones por tienda y Comunicados automáticos (PM Sec. 6, 12, 16)
# ---------------------------------------------------------------------------

DEFAULT_COMMUNICATION_PREFERENCES: List[Dict[str, Any]] = [
    {
        "event_key": "pedido_aprobado",
        "label": "Pedido de compra aprobado",
        "enabled": True,
        "recipients_roles": ["compras", "almacen", "direccion"],
    },
    {
        "event_key": "promocion_programada",
        "label": "Promoción programada o vigente",
        "enabled": True,
        "recipients_roles": ["gerente_tienda", "gerente_comercial", "direccion"],
    },
    {
        "event_key": "ajuste_dinamico",
        "label": "Ajuste dinámico de descuento aplicado",
        "enabled": True,
        "recipients_roles": ["gerente_tienda", "gerente_comercial"],
    },
    {
        "event_key": "intercambio_exhibicion",
        "label": "Intercambio de exhibición aprobado",
        "enabled": True,
        "recipients_roles": ["gerente_tienda", "almacen", "gerente_comercial"],
    },
    {
        "event_key": "llegada_proxima",
        "label": "Llegada próxima de mercancía (15 días)",
        "enabled": True,
        "recipients_roles": ["almacen", "compras", "gerente_tienda"],
    },
    {
        "event_key": "orden_vencida",
        "label": "Orden de compra vencida",
        "enabled": True,
        "recipients_roles": ["compras", "direccion"],
    },
    {
        "event_key": "cambio_estatus_rezagado_baja",
        "label": "Cambio a Rezagado, Outlet o Baja",
        "enabled": True,
        "recipients_roles": ["gerente_tienda", "gerente_comercial", "almacen"],
    },
]


@admin_bp.route("/api/config/characteristics", methods=["GET"])
@auth_required("configuracion")
def list_characteristics():
    conn = get_db()
    user = g.current_user

    def _build():
        rows = conn.execute(
            "SELECT * FROM characteristics_catalog ORDER BY active DESC, name ASC"
        ).fetchall()
        items = [dict(r) for r in rows]
        for it in items:
            it["active"] = bool(it["active"])
        return {"characteristics": items, "can_edit": user["role"] == "gerente_comercial"}

    return cached_json_ok("config_characteristics", _build, user, conn=conn)


@admin_bp.route("/api/config/characteristics", methods=["POST"])
@auth_required("configuracion")
def save_characteristic():
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}

    auth_info = authorize_field_edit(
        conn,
        user,
        "characteristics_json",
        password=data.get("password"),
        reason=data.get("reason") or "Administración de catálogo de características",
    )

    char_id = data.get("id")
    action = (data.get("action") or "").strip().lower()
    if char_id and action == "deactivate":
        existing = conn.execute(
            "SELECT * FROM characteristics_catalog WHERE id = ?", (int(char_id),)
        ).fetchone()
        if not existing:
            raise ValidationSecurityError("Característica no encontrada.")
        conn.execute("UPDATE characteristics_catalog SET active = 0 WHERE id = ?", (int(char_id),))
        record_audit(
            conn,
            user=user,
            entity_type="characteristic",
            entity_id=int(char_id),
            field_name="active",
            old_value="1",
            new_value="0",
            reason=auth_info["reason"] or "Desactivar característica",
            on_behalf_of=auth_info["on_behalf_of"],
        )
        conn.commit()
        invalidate_caches()
        return json_ok({"ok": True, "id": int(char_id), "active": False}, user)

    name = (data.get("name") or "").strip()
    description = (data.get("description") or "").strip()
    if char_id:
        existing = conn.execute(
            "SELECT * FROM characteristics_catalog WHERE id = ?", (int(char_id),)
        ).fetchone()
        if not existing:
            raise ValidationSecurityError("Característica no encontrada.")
        new_name = name or existing["name"]
        new_desc = description if "description" in data else existing["description"]
        new_active = (1 if data["active"] else 0) if "active" in data else int(existing["active"])
        try:
            conn.execute(
                "UPDATE characteristics_catalog SET name = ?, description = ?, active = ? WHERE id = ?",
                (new_name, new_desc, new_active, int(char_id)),
            )
        except sqlite3.IntegrityError:
            raise ValidationSecurityError(f"La característica '{new_name}' ya existe.")
        record_audit(
            conn,
            user=user,
            entity_type="characteristic",
            entity_id=int(char_id),
            field_name="characteristic_update",
            old_value=existing["name"],
            new_value=new_name,
            reason=auth_info["reason"] or "Actualización de característica",
            on_behalf_of=auth_info["on_behalf_of"],
        )
        conn.commit()
        invalidate_caches()
        return json_ok({"ok": True, "id": int(char_id), "name": new_name, "active": bool(new_active)}, user)

    if not name:
        raise ValidationSecurityError("Indica el nombre de la característica.")
    try:
        cur = conn.execute(
            """
            INSERT INTO characteristics_catalog (name, description, active, created_by, created_at)
            VALUES (?, ?, 1, ?, ?)
            """,
            (name, description, user["username"], now_iso()),
        )
    except sqlite3.IntegrityError:
        raise ValidationSecurityError(f"La característica '{name}' ya existe.")
    new_id = int(cur.lastrowid)
    record_audit(
        conn,
        user=user,
        entity_type="characteristic",
        entity_id=new_id,
        field_name="characteristic_create",
        old_value="",
        new_value=name,
        reason=auth_info["reason"] or "Alta de característica",
        on_behalf_of=auth_info["on_behalf_of"],
    )
    conn.commit()
    invalidate_caches()
    return json_ok({"ok": True, "id": new_id, "name": name, "description": description, "active": True}, user, status=201)


@admin_bp.route("/api/config/top-subcategories", methods=["GET"])
@auth_required("configuracion")
def list_top_subcategories():
    conn = get_db()
    user = g.current_user

    def _build():
        rows = conn.execute(
            "SELECT * FROM top_subcategories ORDER BY category, name"
        ).fetchall()
        return {"subcategories": [dict(r) for r in rows], "can_edit": user["role"] == "direccion"}

    return cached_json_ok("config_top_subcategories", _build, user, conn=conn)


@admin_bp.route("/api/config/top-subcategories", methods=["POST"])
@auth_required("configuracion")
def update_top_subcategory():
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}

    auth_info = authorize_field_edit(
        conn,
        user,
        "top_subcategory_size",
        password=data.get("password"),
        reason=data.get("reason"),
    )

    sc_id = data.get("id")
    raw_size = data.get("top_size")
    if not sc_id or raw_size is None:
        raise ValidationSecurityError("Indica la subcategoría (id) y el tamaño Top (2 a 8).")
    try:
        top_size = int(raw_size)
    except (ValueError, TypeError):
        raise ValidationSecurityError("El tamaño Top debe ser un entero entre 2 y 8.")
    if top_size < 2 or top_size > 8:
        raise ValidationSecurityError("El tamaño de Top por subcategoría debe estar entre 2 y 8.")

    existing = conn.execute("SELECT * FROM top_subcategories WHERE id = ?", (int(sc_id),)).fetchone()
    if not existing:
        raise ValidationSecurityError("Subcategoría de Top no encontrada.")

    conn.execute(
        "UPDATE top_subcategories SET top_size = ?, updated_at = ? WHERE id = ?",
        (top_size, now_iso(), int(sc_id)),
    )
    record_audit(
        conn,
        user=user,
        entity_type="top_subcategory",
        entity_id=int(sc_id),
        field_name="top_size",
        old_value=existing["top_size"],
        new_value=top_size,
        reason=auth_info["reason"],
        on_behalf_of=auth_info["on_behalf_of"],
    )
    conn.commit()
    trigger_recompute(conn)
    return json_ok({"ok": True, "id": int(sc_id), "name": existing["name"], "top_size": top_size}, user)


@admin_bp.route("/api/config/store-exceptions", methods=["GET"])
@auth_required("configuracion")
def list_store_exceptions():
    conn = get_db()
    user = g.current_user

    def _build():
        rows = conn.execute(
            """
            SELECT e.*, p.sku, p.name AS product_name, s.code AS store_code, s.name AS store_name
            FROM product_store_exceptions e
            JOIN products p ON p.id = e.product_id
            JOIN stores s ON s.id = e.store_id
            ORDER BY e.active DESC, e.id DESC
            LIMIT 200
            """
        ).fetchall()
        stores = [
            dict(s)
            for s in conn.execute("SELECT id, code, name, format, city FROM stores WHERE active = 1 ORDER BY id").fetchall()
        ]
        items = [dict(r) for r in rows]
        for it in items:
            it["active"] = bool(it["active"])
        return {"exceptions": items, "stores": stores, "can_edit": user["role"] == "gerente_comercial"}

    return cached_json_ok("config_store_exceptions", _build, user, conn=conn)


@admin_bp.route("/api/config/store-exceptions", methods=["POST"])
@auth_required("configuracion")
def save_store_exception():
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}

    auth_info = authorize_field_edit(
        conn,
        user,
        "store_exceptions",
        password=data.get("password"),
        reason=data.get("reason"),
    )

    ex_id = data.get("id")
    action = (data.get("action") or "").strip().lower()
    if ex_id and action == "deactivate":
        existing = conn.execute(
            "SELECT * FROM product_store_exceptions WHERE id = ?", (int(ex_id),)
        ).fetchone()
        if not existing:
            raise ValidationSecurityError("Excepción por tienda no encontrada.")
        conn.execute("UPDATE product_store_exceptions SET active = 0 WHERE id = ?", (int(ex_id),))
        record_audit(
            conn,
            user=user,
            entity_type="store_exception",
            entity_id=int(ex_id),
            product_id=existing["product_id"],
            field_name="active",
            old_value="1",
            new_value="0",
            reason=auth_info["reason"],
            on_behalf_of=auth_info["on_behalf_of"],
        )
        conn.commit()
        trigger_recompute(conn)
        return json_ok({"ok": True, "id": int(ex_id), "active": False}, user)

    product_id = data.get("product_id")
    sku = (data.get("sku") or "").strip()
    if not product_id and sku:
        prow = conn.execute("SELECT id FROM products WHERE LOWER(sku) = LOWER(?) AND archived = 0", (sku,)).fetchone()
        if prow:
            product_id = prow["id"]
    store_id = data.get("store_id")
    ex_type = (data.get("exception_type") or "").strip().lower()
    expires_at = (data.get("expires_at") or "").strip() or None

    if not product_id or not store_id or ex_type not in ("include", "exclude"):
        raise ValidationSecurityError("Indica producto (product_id o sku), tienda (store_id) y tipo ('include' o 'exclude').")

    cur = conn.execute(
        """
        INSERT INTO product_store_exceptions (
            product_id, store_id, exception_type, reason, created_by, expires_at, active, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, 1, ?)
        """,
        (int(product_id), int(store_id), ex_type, auth_info["reason"], user["username"], expires_at, now_iso()),
    )
    new_id = int(cur.lastrowid)
    record_audit(
        conn,
        user=user,
        entity_type="store_exception",
        entity_id=new_id,
        product_id=int(product_id),
        field_name="store_exceptions",
        old_value="",
        new_value=f"store:{store_id} {ex_type}",
        reason=auth_info["reason"],
        on_behalf_of=auth_info["on_behalf_of"],
    )
    conn.commit()
    trigger_recompute(conn)
    return json_ok(
        {
            "ok": True,
            "id": new_id,
            "product_id": int(product_id),
            "store_id": int(store_id),
            "exception_type": ex_type,
            "expires_at": expires_at,
            "active": True,
        },
        user,
        status=201,
    )


def _load_comm_preferences(conn) -> List[Dict[str, Any]]:
    row = conn.execute(
        "SELECT value_text FROM parameters WHERE param_key = 'communication_preferences' AND scope_type = 'global' AND scope_value = '*'"
    ).fetchone()
    if row:
        try:
            parsed = json.loads(row["value_text"])
            if isinstance(parsed, list) and parsed:
                return parsed
        except Exception:
            pass
    return [dict(item) for item in DEFAULT_COMMUNICATION_PREFERENCES]


@admin_bp.route("/api/config/communications", methods=["GET"])
@auth_required("configuracion")
def list_communications():
    conn = get_db()
    user = g.current_user

    def _build():
        rows = conn.execute(
            "SELECT * FROM communications ORDER BY id DESC LIMIT 100"
        ).fetchall()
        comms = []
        for r in rows:
            d = dict(r)
            try:
                d["payload"] = json.loads(d.get("payload_json") or "{}")
            except Exception:
                d["payload"] = d.get("payload_json")
            comms.append(d)
        prefs = _load_comm_preferences(conn)
        return {
            "communications": comms,
            "preferences": prefs,
            "can_edit": user["role"] in ("direccion", "gerente_comercial", "administrador"),
        }

    return cached_json_ok("config_communications", _build, user, conn=conn)


@admin_bp.route("/api/config/communications", methods=["POST"])
@auth_required("configuracion")
def update_communication_preferences():
    conn = get_db()
    user = g.current_user
    if user["role"] not in ("direccion", "gerente_comercial", "administrador"):
        raise PermissionDeniedError("Solo Dirección, Gerente comercial o Administrador pueden editar comunicados automáticos.")

    data = request.get_json(silent=True) or {}
    if not verify_personal_password(user, data.get("password")):
        raise AuthenticationFailedError("Contraseña personal incorrecta para actualizar preferencias de comunicados.")
    cleaned_reason = validate_reason(data.get("reason"))

    incoming = data.get("preferences")
    if not isinstance(incoming, list) or not incoming:
        raise ValidationSecurityError("Envía la lista de preferencias de los 7 eventos de comunicados.")

    default_by_key = {p["event_key"]: p for p in DEFAULT_COMMUNICATION_PREFERENCES}
    normalized: List[Dict[str, Any]] = []
    for item in incoming:
        ekey = (item.get("event_key") or "").strip()
        if ekey not in default_by_key:
            continue
        base = default_by_key[ekey]
        roles_raw = item.get("recipients_roles")
        roles_clean = (
            [r for r in roles_raw if r in ROLES]
            if isinstance(roles_raw, list)
            else list(base["recipients_roles"])
        )
        normalized.append(
            {
                "event_key": ekey,
                "label": base["label"],
                "enabled": bool(item.get("enabled", True)),
                "recipients_roles": roles_clean,
            }
        )
    if not normalized:
        raise ValidationSecurityError("Ningún evento de comunicado válido encontrado.")

    old_prefs = _load_comm_preferences(conn)
    new_json = json.dumps(normalized, ensure_ascii=False)
    existing = conn.execute(
        "SELECT id FROM parameters WHERE param_key = 'communication_preferences' AND scope_type = 'global' AND scope_value = '*'"
    ).fetchone()
    now = now_iso()
    if existing:
        conn.execute(
            "UPDATE parameters SET value_text = ?, updated_by = ?, updated_at = ? WHERE id = ?",
            (new_json, user["username"], now, existing["id"]),
        )
        ent_id = existing["id"]
    else:
        cur = conn.execute(
            """
            INSERT INTO parameters (
                param_key, scope_type, scope_value, value_text, value_type,
                label, description, unit, editable_by, updated_by, updated_at
            ) VALUES ('communication_preferences', 'global', '*', ?, 'json',
                      'Preferencias de comunicados automáticos',
                      'Configuración de envío de los 7 eventos automáticos del sistema (PM Sec. 12).',
                      '', 'direccion', ?, ?)
            """,
            (new_json, user["username"], now),
        )
        ent_id = int(cur.lastrowid)

    record_audit(
        conn,
        user=user,
        entity_type="communications_preferences",
        entity_id=ent_id,
        field_name="communication_preferences",
        old_value=old_prefs,
        new_value=normalized,
        reason=cleaned_reason,
    )
    conn.commit()
    invalidate_caches()
    return json_ok({"ok": True, "preferences": normalized}, user)
