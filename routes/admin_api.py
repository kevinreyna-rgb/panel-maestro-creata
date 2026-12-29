"""Rutas de Configuración, Parámetros, Permisos, Bitácora inalterable, Carga masiva,
Certificaciones y Log de modo sandbox Odoo 19.
"""

from __future__ import annotations

import json
import math
import sqlite3
from typing import Any, Dict, List

from flask import Blueprint, Response, current_app, g, request, send_file

from connectors.live_sync import get_connections_status, sync_all_sources
from connectors.odoo_adapter import get_odoo_adapter
from db import now_iso, parse_param_value, set_param_value
from routes import auth_required, cached_json_ok, get_db, invalidate_caches, json_ok, trigger_recompute
from security import (
    ACTION_PERMISSIONS,
    AuthenticationFailedError,
    FIELD_PERMISSIONS,
    LOCKED_FIELDS,
    PermissionDeniedError,
    ROLE_LABELS,
    ROLES,
    SPACE_ACCESS,
    SYSTEM_OWNER_EMAILS,
    ValidationSecurityError,
    authorize_action,
    authorize_field_edit,
    bump_role_session_version,
    bump_user_session_version,
    can_manage_accounts,
    check_accounts_admin,
    check_system_owner,
    get_active_delegations,
    get_all_role_permissions,
    get_field_access_for_user,
    get_user_by_id,
    hash_password,
    is_system_owner,
    public_user_view,
    record_audit,
    record_bulk_audit,
    update_role_permissions,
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

VALID_STATUSES = frozenset(
    {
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
)


def _escape_like(term: str) -> str:
    """Escapa comodines SQL LIKE (`\\`, `%`, `_`) para búsqueda literal segura."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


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
    can_edit = bool(get_field_access_for_user(conn, user, "parameters")["editable"])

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
                    "can_edit": can_edit,
                    "updated_by": r["updated_by"],
                    "updated_at": r["updated_at"],
                }
            )
        return {"parameters": params_out}

    return cached_json_ok("config_parameters", _build, user, conn=conn, extra_stamp=can_edit)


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
# Usuarios, cuentas, roles, permisos y suplentes
# (Gestión completa exclusiva de Kevin y Dirección; 403 para otros roles)
# ---------------------------------------------------------------------------

SPACE_CATALOG: List[Dict[str, str]] = [
    {"key": "inicio", "label": "Inicio"},
    {"key": "panel_maestro", "label": "Panel maestro"},
    {"key": "presupuesto", "label": "Presupuesto"},
    {"key": "promociones", "label": "Promociones"},
    {"key": "tiendas", "label": "Tiendas"},
    {"key": "analisis", "label": "Análisis"},
    {"key": "analisis_inventario", "label": "Análisis de inventario"},
    {"key": "configuracion", "label": "Configuración"},
]

FIELD_LABELS: Dict[str, str] = {
    "manual_order_qty": "Cantidad a pedir",
    "min_order_qty": "Mínimo de compra",
    "order_multiple": "Múltiplo de compra",
    "supplier_sku": "Clave de proveedor",
    "dimensions": "Medidas",
    "simplified_min_qty": "Mínimo simplificado",
    "simplified_max_qty": "Máximo simplificado",
    "cost": "Costo de proveedor",
    "list_price": "Precio de lista",
    "cbm": "Volumen (CBM)",
    "production_days": "Días de producción",
    "supplier_payment_terms": "Condición de pago",
    "supplier_freight": "Flete de proveedor",
    "product_certify": "Certificar datos maestros",
    "manual_discount_pct": "Nuevo descuento",
    "characteristics_json": "Características",
    "set_number": "Número de set",
    "set_role": "Rol en set",
    "set_qty_per_set": "Piezas por set",
    "status": "Estatus",
    "allowed_formats_json": "Formatos permitidos",
    "allowed_cities_json": "Ciudades permitidas",
    "store_exceptions": "Excepciones por tienda",
    "is_top_manual": "Top manual",
    "replaces_product_id": "Sustituye a",
    "peak_classification": "Clasificación de picos",
    "parameters": "Parámetros del sistema",
    "top_subcategory_size": "Tamaño Top por subcategoría",
    "comments": "Comentarios y tareas",
}

ACTION_LABELS: Dict[str, str] = {
    "proposal_submit": "Enviar propuesta de pedido",
    "proposal_decide": "Aprobar o rechazar pedido",
    "po_cancel": "Cancelar orden de compra",
    "po_request_date": "Exigir fecha al proveedor",
    "budget_apply_simulator": "Aplicar simulador de presupuesto",
    "discount_batch_schedule": "Programar descuentos",
    "discount_batch_apply": "Aplicar descuento dinámico",
    "discount_batch_cancel": "Cancelar lote de promoción",
    "rezagado_clock_control": "Pausar o adelantar reloj de rezagados",
    "discount_off_ladder": "Descuento fuera de múltiplos de 5",
    "discount_margin_cut": "Activar corte de rotación sin piso de margen",
    "inventory_analysis_approve": "Aprobar movimientos y cortes de análisis de inventario",
    "inventory_analysis_convert": "Convertir plan en intercambios y lotes de descuento",
    "inventory_analysis_po_action": "Pausar, reducir o cancelar órdenes sin coherencia",
    "inventory_analysis_po_bet": "Marcar orden de compra como apuesta",
    "inventory_analysis_rotation_cut": "Activar corte de rotación sin piso de margen",
    "inventory_analysis_store_accept": "Aceptar o comentar movimientos de tienda",
    "inventory_analysis_inspect_store": "Registrar revisión de salida en tienda (2+ fotos)",
    "inventory_analysis_inspect_cedis": "Dictaminar revisión al recibir en CEDIS",
    "exchange_submit": "Solicitar intercambio de exhibición",
    "exchange_approve": "Aprobar intercambio de exhibición",
    "store_move_floor": "Poner en piso / Pasar a bodega",
    "stockout_notice": "Notificar producto sin stock",
    "store_capacity_edit": "Editar capacidad de tienda",
    "product_create": "Alta de producto",
    "product_onboarding_approve": "Aprobar alta de producto",
    "admin_manage_delegates": "Gestionar suplentes",
    "import_excel": "Carga masiva desde Excel",
}


def _build_permissions_catalog() -> Dict[str, Any]:
    fields_out = [
        {
            "key": fname,
            "label": FIELD_LABELS.get(fname, fname),
            "level": spec["level"],
            "protected": spec["level"] == "protegida",
        }
        for fname, spec in FIELD_PERMISSIONS.items()
        if fname not in LOCKED_FIELDS
    ]
    actions_out = [
        {
            "key": aname,
            "label": ACTION_LABELS.get(aname, aname),
            "protected": bool(spec["protected"]),
        }
        for aname, spec in ACTION_PERMISSIONS.items()
        if aname != "admin_manage_users"
    ]
    return {
        "spaces": list(SPACE_CATALOG),
        "fields": fields_out,
        "actions": actions_out,
        "locked_fields": sorted(LOCKED_FIELDS),
    }


def _sanitize_custom_permissions(raw: Any) -> Dict[str, Any]:
    """Valida y normaliza `custom_permissions` por usuario respetando invariantes de seguridad."""
    if raw is None or raw == "":
        return {}
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except Exception:
            raise ValidationSecurityError("custom_permissions debe ser un objeto JSON válido.")
    elif isinstance(raw, dict):
        parsed = raw
    else:
        raise ValidationSecurityError("custom_permissions debe ser un objeto JSON.")

    if not isinstance(parsed, dict):
        raise ValidationSecurityError("custom_permissions debe ser un objeto JSON.")

    universes = {
        "spaces": set(SPACE_ACCESS.keys()),
        "fields": set(FIELD_PERMISSIONS.keys()) - set(LOCKED_FIELDS),
        "actions": set(ACTION_PERMISSIONS.keys()) - {"admin_manage_users"},
    }
    cleaned: Dict[str, Any] = {}

    for base_key, valid_set in universes.items():
        if base_key in parsed:
            val = parsed[base_key]
            if isinstance(val, list):
                cleaned[base_key] = sorted({str(x) for x in val if str(x) in valid_set})
            elif isinstance(val, dict):
                sub = {str(k): bool(v) for k, v in val.items() if str(k) in valid_set}
                if sub:
                    cleaned[base_key] = sub
        for suffix in ("_add", "_remove"):
            k = f"{base_key}{suffix}"
            if k in parsed and isinstance(parsed[k], list):
                items = sorted({str(x) for x in parsed[k] if str(x) in valid_set})
                if items:
                    cleaned[k] = items

    if "can_access_panel" in parsed and isinstance(parsed["can_access_panel"], bool):
        cleaned["can_access_panel"] = parsed["can_access_panel"]

    return cleaned


@admin_bp.route("/api/config/users", methods=["GET"])
@auth_required("configuracion")
def list_users():
    """Lista las cuentas registradas del proyecto (exclusivo de Kevin y Dirección)."""
    conn = get_db()
    user = g.current_user
    check_accounts_admin(user)
    rows = conn.execute(
        """
        SELECT u.id, u.username, u.full_name, u.email, u.alt_email, u.role, u.store_id,
               u.active, u.must_change_password, u.custom_permissions_json, u.created_at,
               s.code AS store_code, s.name AS store_name
        FROM users u
        LEFT JOIN stores s ON s.id = u.store_id
        ORDER BY u.active DESC, u.id ASC
        """
    ).fetchall()
    stores = [
        dict(s)
        for s in conn.execute(
            "SELECT id, code, name, format, city FROM stores WHERE active = 1 ORDER BY id"
        ).fetchall()
    ]
    users_out = []
    for r in rows:
        d = dict(r)
        try:
            custom_perms = json.loads(d.get("custom_permissions_json") or "{}")
            if not isinstance(custom_perms, dict):
                custom_perms = {}
        except Exception:
            custom_perms = {}
        users_out.append(
            {
                "id": d["id"],
                "username": d["username"],
                "full_name": d["full_name"],
                "email": d.get("email") or "",
                "alt_email": d.get("alt_email"),
                "role": d["role"],
                "role_label": ROLE_LABELS.get(d["role"], d["role"]),
                "store_id": d["store_id"],
                "store_code": d["store_code"],
                "store_name": d["store_name"],
                "active": bool(d["active"]),
                "must_change_password": bool(d.get("must_change_password", 0)),
                "custom_permissions": custom_perms,
                "is_system_owner": is_system_owner(d),
                "can_manage_accounts": can_manage_accounts(d),
                "created_at": d["created_at"],
            }
        )

    return json_ok(
        {
            "users": users_out,
            "roles": [{"key": k, "label": ROLE_LABELS[k]} for k in ROLES],
            "stores": stores,
            "can_manage_accounts": True,
            "is_system_owner": is_system_owner(user),
        },
        user,
    )


@admin_bp.route("/api/config/users", methods=["POST"])
@auth_required("configuracion")
def save_user():
    conn = get_db()
    user = g.current_user
    check_accounts_admin(user)
    data = request.get_json(silent=True) or {}

    auth_info = authorize_action(
        conn,
        user,
        "admin_manage_users",
        password=data.get("password"),
        reason=data.get("reason"),
    )

    target_id = data.get("id")
    username = (data.get("username") or "").strip().lower()
    full_name = (data.get("full_name") or "").strip()
    email = (data.get("email") or "").strip().lower()
    has_alt_email = "alt_email" in data
    alt_email_raw = (data.get("alt_email") or "").strip().lower() if has_alt_email else None
    alt_email = alt_email_raw or None
    role = (data.get("role") or "").strip()
    store_id = data.get("store_id")
    if store_id == "" or store_id is False:
        store_id = None
    has_active = "active" in data
    active_input = 1 if data.get("active", True) else 0
    new_password = data.get("new_password") or data.get("temp_password") or data.get("user_password")
    has_must_change = "must_change_password" in data
    has_custom_perms = "custom_permissions" in data or "custom_permissions_json" in data
    custom_perms_clean = (
        _sanitize_custom_permissions(
            data["custom_permissions"] if "custom_permissions" in data else data.get("custom_permissions_json")
        )
        if has_custom_perms
        else None
    )

    if role and role not in ROLES:
        raise ValidationSecurityError(f"Rol no válido: {role}")
    if new_password is not None and str(new_password) != "" and len(str(new_password)) < 6:
        raise ValidationSecurityError("La contraseña asignada debe tener al menos 6 caracteres.")

    if target_id:
        existing = get_user_by_id(conn, int(target_id))
        if not existing:
            raise ValidationSecurityError("Usuario no encontrado.")

        new_username = username if ("username" in data and username) else existing["username"]
        new_role = role or existing["role"]
        new_full_name = full_name or existing["full_name"]
        if "email" in data:
            new_email = email
        elif (
            "username" in data
            and new_username != existing["username"]
            and "@" in new_username
            and (existing.get("email") or "").strip().lower() == (existing["username"] or "").strip().lower()
        ):
            new_email = new_username
        else:
            new_email = existing.get("email") or ""
        new_alt_email = alt_email if has_alt_email else existing.get("alt_email")
        new_store_id = (int(store_id) if store_id is not None else None) if "store_id" in data else existing.get("store_id")
        new_active = active_input if has_active else int(existing.get("active", 1))
        if new_role == "gerente_tienda" and not new_store_id:
            raise ValidationSecurityError("El rol Gerente de tienda requiere asignar una tienda.")
        if new_role not in ("gerente_tienda", "asesor_ventas"):
            new_store_id = None

        # Proteger la cuenta del propietario técnico y bloquear escalada a SYSTEM_OWNER_EMAILS por terceros
        if not is_system_owner(user):
            existing_identities = {
                "username": (existing.get("username") or "").strip().lower(),
                "email": (existing.get("email") or "").strip().lower(),
                "alt_email": (existing.get("alt_email") or "").strip().lower(),
            }
            new_identities = {
                "username": (new_username or "").strip().lower(),
                "email": (new_email or "").strip().lower(),
                "alt_email": (new_alt_email or "").strip().lower(),
            }
            for id_field, id_val in new_identities.items():
                if id_val and id_val in SYSTEM_OWNER_EMAILS and (
                    not is_system_owner(existing) or id_val != existing_identities[id_field]
                ):
                    raise PermissionDeniedError(
                        "Solo el propietario técnico del sistema puede asignar correos reservados del propietario."
                    )
                if is_system_owner(existing) and id_val != existing_identities[id_field]:
                    raise PermissionDeniedError(
                        "No se pueden modificar los correos ni el usuario del propietario técnico del sistema."
                    )

        if is_system_owner(existing) and not is_system_owner(user):
            if new_active == 0 or new_role == "asesor_ventas" or new_password:
                raise PermissionDeniedError(
                    "No se puede desactivar, bloquear ni restablecer la contraseña del propietario técnico del sistema."
                )

        new_custom_json = (
            json.dumps(custom_perms_clean, ensure_ascii=False)
            if has_custom_perms
            else (existing.get("custom_permissions_json") or "{}")
        )
        if new_password:
            new_must_change = 1 if (not has_must_change or bool(data.get("must_change_password"))) else 0
        elif has_must_change:
            new_must_change = 1 if bool(data.get("must_change_password")) else 0
        else:
            new_must_change = int(existing.get("must_change_password") or 0)

        try:
            conn.execute(
                """
                UPDATE users
                SET username = ?, full_name = ?, email = ?, alt_email = ?,
                    role = ?, store_id = ?, active = ?,
                    must_change_password = ?, custom_permissions_json = ?
                WHERE id = ?
                """,
                (
                    new_username,
                    new_full_name,
                    new_email,
                    new_alt_email,
                    new_role,
                    new_store_id,
                    new_active,
                    new_must_change,
                    new_custom_json,
                    int(target_id),
                ),
            )
        except sqlite3.IntegrityError:
            raise ValidationSecurityError(f"El usuario '{new_username}' ya existe.")

        pwd_note = ""
        if new_password:
            conn.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (hash_password(str(new_password)), int(target_id)),
            )
            pwd_note = f",password_reset=true,must_change_password={new_must_change}"

        if (
            new_password
            or new_active == 0
            or new_role != existing["role"]
            or new_custom_json != (existing.get("custom_permissions_json") or "{}")
        ):
            bump_user_session_version(conn, int(target_id))

        old_summary = (
            f"username={existing['username']},role={existing['role']},active={existing['active']},"
            f"store={existing['store_id']},must_change={int(existing.get('must_change_password') or 0)},"
            f"custom={existing.get('custom_permissions_json') or '{}'}"
        )
        new_summary = (
            f"username={new_username},role={new_role},active={new_active},"
            f"store={new_store_id},must_change={new_must_change},custom={new_custom_json}{pwd_note}"
        )
        record_audit(
            conn,
            user=user,
            entity_type="user",
            entity_id=int(target_id),
            field_name="user_update",
            old_value=old_summary,
            new_value=new_summary,
            reason=auth_info["reason"],
            on_behalf_of=auth_info["on_behalf_of"],
        )
        conn.commit()
        invalidate_caches()
        fresh = get_user_by_id(conn, int(target_id))
        return json_ok(
            {
                "ok": True,
                "id": int(target_id),
                "user": public_user_view(fresh, conn=conn) if fresh else None,
            },
            user,
        )

    if not username or not full_name or not role or not new_password:
        raise ValidationSecurityError(
            "Faltan campos obligatorios para crear usuario: username, full_name, role y contraseña temporal."
        )
    if role == "gerente_tienda" and not store_id:
        raise ValidationSecurityError("El rol Gerente de tienda requiere asignar una tienda.")

    final_email = email or (username if "@" in username else "")
    if not is_system_owner(user):
        candidate_identities = {
            val.strip().lower()
            for val in (username, final_email, alt_email or "")
            if val and val.strip()
        }
        if candidate_identities & SYSTEM_OWNER_EMAILS:
            raise PermissionDeniedError(
                "Solo el propietario técnico del sistema puede asignar correos reservados del propietario."
            )

    final_store_id = int(store_id) if (store_id and role in ("gerente_tienda", "asesor_ventas")) else None
    final_must_change = 1 if (not has_must_change or bool(data.get("must_change_password"))) else 0
    final_custom_json = json.dumps(custom_perms_clean or {}, ensure_ascii=False)

    try:
        cur = conn.execute(
            """
            INSERT INTO users (
                username, full_name, email, alt_email, role, store_id,
                password_hash, active, must_change_password, custom_permissions_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                username,
                full_name,
                final_email,
                alt_email,
                role,
                final_store_id,
                hash_password(str(new_password)),
                active_input,
                final_must_change,
                final_custom_json,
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
        new_value=f"{username} ({role});must_change_password={final_must_change};custom={final_custom_json}",
        reason=auth_info["reason"],
        on_behalf_of=auth_info["on_behalf_of"],
    )
    conn.commit()
    invalidate_caches()
    fresh = get_user_by_id(conn, new_id)
    return json_ok(
        {
            "ok": True,
            "id": new_id,
            "username": username,
            "role": role,
            "user": public_user_view(fresh, conn=conn) if fresh else None,
        },
        user,
        status=201,
    )


@admin_bp.route("/api/config/users/<int:user_id>/reset-password", methods=["POST"])
@auth_required("configuracion")
def reset_user_temp_password(user_id: int):
    """Restablece la contraseña temporal de un usuario y activa `must_change_password = 1` (Kevin o Dirección)."""
    conn = get_db()
    user = g.current_user
    check_accounts_admin(user)
    data = request.get_json(silent=True) or {}

    auth_info = authorize_action(
        conn,
        user,
        "admin_manage_users",
        password=data.get("password"),
        reason=data.get("reason"),
    )

    existing = get_user_by_id(conn, int(user_id))
    if not existing:
        raise ValidationSecurityError("Usuario no encontrado.")
    if is_system_owner(existing) and not is_system_owner(user):
        raise PermissionDeniedError(
            "No se puede restablecer la contraseña del propietario técnico del sistema."
        )

    temp_pwd = data.get("new_password") or data.get("temp_password") or ""
    if len(str(temp_pwd)) < 6:
        raise ValidationSecurityError("La contraseña temporal debe tener al menos 6 caracteres.")

    must_change = 1 if data.get("must_change_password", True) else 0
    conn.execute(
        "UPDATE users SET password_hash = ?, must_change_password = ? WHERE id = ?",
        (hash_password(str(temp_pwd)), must_change, int(user_id)),
    )
    bump_user_session_version(conn, int(user_id))
    record_audit(
        conn,
        user=user,
        entity_type="user",
        entity_id=int(user_id),
        field_name="password_reset",
        old_value="[redacted]",
        new_value=f"temp_password_reset;must_change_password={must_change}",
        reason=auth_info["reason"],
        on_behalf_of=auth_info["on_behalf_of"],
    )
    conn.commit()
    invalidate_caches()
    return json_ok(
        {
            "ok": True,
            "id": int(user_id),
            "username": existing["username"],
            "must_change_password": bool(must_change),
        },
        user,
    )


@admin_bp.route("/api/config/roles", methods=["GET"])
@admin_bp.route("/api/config/role-permissions", methods=["GET"])
@auth_required("configuracion")
def get_roles_permissions():
    """Devuelve la matriz editable de permisos de los 7 roles (exclusivo de Kevin y Dirección)."""
    conn = get_db()
    user = g.current_user
    check_accounts_admin(user)

    roles_map = get_all_role_permissions(conn)
    roles_list = [roles_map[r] for r in ROLES if r in roles_map]
    return json_ok(
        {
            "roles": roles_list,
            "roles_by_key": roles_map,
            "catalog": _build_permissions_catalog(),
            "can_edit": True,
        },
        user,
    )


@admin_bp.route("/api/config/roles", methods=["POST"])
@admin_bp.route("/api/config/role-permissions", methods=["POST"])
@auth_required("configuracion")
def save_roles_permissions():
    """Actualiza permisos por rol en `role_permissions` (exclusivo de Kevin y Dirección, con contraseña + motivo)."""
    conn = get_db()
    user = g.current_user
    check_accounts_admin(user)
    data = request.get_json(silent=True) or {}

    auth_info = authorize_action(
        conn,
        user,
        "admin_manage_users",
        password=data.get("password"),
        reason=data.get("reason"),
    )

    items = data.get("roles")
    if isinstance(items, list) and items:
        entries = items
    elif data.get("role"):
        entries = [data]
    else:
        raise ValidationSecurityError("Indica el rol o lista de roles a actualizar.")

    current_map = get_all_role_permissions(conn)
    updated_entries: List[Dict[str, Any]] = []

    for item in entries:
        if not isinstance(item, dict):
            raise ValidationSecurityError("Cada entrada de rol debe ser un objeto JSON.")
        role_key = (item.get("role") or "").strip()
        if role_key not in ROLES:
            raise ValidationSecurityError(f"Rol no válido: {role_key}")

        prev = current_map.get(role_key) or {"spaces": [], "capabilities": {}}
        spaces_in = item.get("spaces") if "spaces" in item else prev["spaces"]
        if not isinstance(spaces_in, list):
            raise ValidationSecurityError("`spaces` debe ser una lista de espacios.")
        spaces_clean = list(spaces_in)

        prev_caps = dict(prev.get("capabilities") or {})
        raw_caps = item.get("capabilities")
        caps_clean = dict(prev_caps)
        if isinstance(raw_caps, dict):
            caps_clean.update(raw_caps)
        for flat_key in ("fields", "actions", "can_access_panel", "hide_financials", "own_store_only"):
            if flat_key in item:
                caps_clean[flat_key] = item[flat_key]

        # Salvaguarda: Dirección conserva acceso al panel y a Configuración para no bloquearse a sí misma
        if role_key == "direccion":
            caps_clean["can_access_panel"] = True
            if "configuracion" not in spaces_clean:
                spaces_clean.append("configuracion")

        saved = update_role_permissions(
            conn,
            role_key,
            spaces_clean,
            caps_clean,
            user["username"],
            acting_user=user,
            reason=auth_info["reason"],
        )
        if not saved["capabilities"].get("can_access_panel", True):
            bump_role_session_version(conn, role_key)
        updated_entries.append(saved)

    conn.commit()
    invalidate_caches()

    fresh_map = get_all_role_permissions(conn)
    fresh_list = [fresh_map[r] for r in ROLES if r in fresh_map]
    return json_ok(
        {
            "ok": True,
            "updated": updated_entries,
            "roles": fresh_list,
            "roles_by_key": fresh_map,
        },
        user,
    )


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
            clauses.append(
                "(LOWER(COALESCE(p.sku, '')) LIKE ? ESCAPE '\\' OR LOWER(COALESCE(p.name, '')) LIKE ? ESCAPE '\\')"
            )
            like = f"%{_escape_like(product_id.lower())}%"
            params.extend([like, like])
    if username:
        clauses.append("LOWER(a.username) LIKE ? ESCAPE '\\'")
        params.append(f"%{_escape_like(username.lower())}%")
    if field:
        clauses.append("LOWER(a.field_name) LIKE ? ESCAPE '\\'")
        params.append(f"%{_escape_like(field.lower())}%")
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

    try:
        parsed = parse_master_data_excel(file_bytes)
    except Exception as exc:
        raise ValidationSecurityError("No se pudo leer el archivo Excel (.xlsx). Verifica que sea válido.") from exc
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

    # Precomputar permisos por campo según FIELD_PERMISSIONS del actor (y suplencias activas)
    active_delegations = get_active_delegations(conn, int(user["id"]))
    can_edit_field: Dict[str, bool] = {}
    for db_col in set(editable_col_map.values()):
        if db_col in FIELD_PERMISSIONS:
            can_edit_field[db_col] = bool(
                get_field_access_for_user(
                    conn, user, db_col, active_delegations=active_delegations
                )["editable"]
            )

    row_errors = list(parsed["errors"])
    unauthorized_fields: set[str] = set()
    planned_updates: List[tuple[Dict[str, Any], Dict[str, Any]]] = []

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
        item_errs: List[str] = []
        for src_key, db_col in editable_col_map.items():
            if src_key not in item or item[src_key] is None:
                continue
            new_val = item[src_key]
            if db_col == "status":
                new_val = str(new_val).strip()
            if str(prod_dict.get(db_col)) == str(new_val):
                continue

            if db_col in FIELD_PERMISSIONS and not can_edit_field.get(db_col, False):
                unauthorized_fields.add(db_col)
                continue

            if db_col == "status" and new_val not in VALID_STATUSES:
                item_errs.append(f"Estatus inválido '{new_val}'.")
                continue
            if db_col in ("min_order_qty", "order_multiple") and int(new_val) < 1:
                item_errs.append(f"{db_col} debe ser al menos 1.")
                continue
            if db_col in ("cost", "list_price", "cbm"):
                fval = float(new_val)
                if not math.isfinite(fval) or fval < 0:
                    item_errs.append(f"{db_col} debe ser un número mayor o igual a 0.")
                    continue
                new_val = fval
            elif db_col == "production_days":
                ival = int(new_val)
                if ival < 0:
                    item_errs.append("production_days no puede ser negativo.")
                    continue
                new_val = ival

            updates[db_col] = new_val

        if item_errs:
            row_errors.append({"row": item.get("_row_num"), "sku": sku, "error": "; ".join(item_errs)})
        if updates:
            planned_updates.append((prod_dict, updates))

    if unauthorized_fields:
        raise PermissionDeniedError(
            f"Tu rol ({ROLE_LABELS.get(user['role'], user['role'])}) no tiene permiso para modificar los campos: "
            + ", ".join(sorted(unauthorized_fields))
            + "."
        )

    if not planned_updates and row_errors:
        return json_ok(
            {
                "ok": False,
                "updated": 0,
                "imported": 0,
                "errors": row_errors,
                "headers_found": parsed["headers_found"],
            },
            user,
            status=400,
        )

    updated_count = 0
    audit_entries: List[Dict[str, Any]] = []
    for prod_dict, updates in planned_updates:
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
    raw_product_id = data.get("product_id")
    if not raw_product_id or isinstance(raw_product_id, bool):
        raise ValidationSecurityError("Falta el identificador del producto.")
    try:
        product_id = int(raw_product_id)
    except (TypeError, ValueError) as exc:
        raise ValidationSecurityError("Identificador de producto inválido.") from exc

    auth_info = authorize_field_edit(
        conn,
        user,
        "product_certify",
        password=data.get("password"),
        reason=data.get("reason"),
    )

    prod = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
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
            if not db_col or v is None or str(v).strip() == "":
                continue
            if db_col in ("cost", "list_price", "cbm"):
                if isinstance(v, bool):
                    raise ValidationSecurityError(f"El valor de '{db_col}' debe ser numérico mayor o igual a 0.")
                try:
                    num = float(v)
                except (TypeError, ValueError) as exc:
                    raise ValidationSecurityError(f"El valor de '{db_col}' no es un número válido.") from exc
                if not math.isfinite(num) or num < 0.0:
                    raise ValidationSecurityError(f"El valor de '{db_col}' debe ser mayor o igual a 0.")
                db_updates[db_col] = num
            elif db_col == "production_days":
                if isinstance(v, bool):
                    raise ValidationSecurityError("Los días de producción deben ser un entero mayor o igual a 0.")
                try:
                    num_f = float(v)
                except (TypeError, ValueError) as exc:
                    raise ValidationSecurityError("Los días de producción deben ser un entero válido.") from exc
                if not math.isfinite(num_f) or num_f < 0.0 or not num_f.is_integer():
                    raise ValidationSecurityError("Los días de producción deben ser un entero mayor o igual a 0.")
                db_updates[db_col] = int(num_f)
            elif db_col == "status":
                status_val = str(v).strip()
                if status_val not in VALID_STATUSES:
                    raise ValidationSecurityError(f"Estatus inválido: '{status_val}'.")
                db_updates[db_col] = status_val
            cert_map[db_col] = cert_stamp
    else:
        # Certifica todos los campos críticos que ya tengan valor válido
        for fkey in ("cost", "list_price", "cbm", "production_days", "status"):
            val = prod_dict.get(fkey)
            if fkey == "cost" and (val is None or float(val or 0) <= 1):
                continue
            if fkey in ("list_price", "cbm", "production_days") and (val is None or float(val or 0) <= 0):
                continue
            if fkey == "status" and (not val or val == "Sin definir" or val not in VALID_STATUSES):
                continue
            cert_map[fkey] = cert_stamp

    if db_updates:
        set_clause = ", ".join(f"{col} = ?" for col in db_updates)
        conn.execute(
            f"UPDATE products SET {set_clause}, certified_fields_json = ? WHERE id = ?",
            list(db_updates.values()) + [json.dumps(cert_map, ensure_ascii=False), product_id],
        )
    else:
        conn.execute(
            "UPDATE products SET certified_fields_json = ? WHERE id = ?",
            (json.dumps(cert_map, ensure_ascii=False), product_id),
        )

    record_audit(
        conn,
        user=user,
        entity_type="product",
        entity_id=product_id,
        product_id=product_id,
        field_name="certified_fields_json",
        old_value=prod_dict.get("certified_fields_json"),
        new_value=cert_map,
        reason=auth_info["reason"],
        on_behalf_of=auth_info["on_behalf_of"],
    )
    conn.commit()
    trigger_recompute(conn)

    return json_ok({"ok": True, "product_id": product_id, "certified_fields": cert_map}, user)


@admin_bp.route("/api/config/products/approve-onboarding", methods=["POST"])
@auth_required("configuracion")
def approve_product_onboarding():
    """Aprueba el alta (`onboarding_approved = 1`) de uno o varios productos (Dirección con contraseña)."""
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    auth_info = authorize_action(
        conn,
        user,
        "product_onboarding_approve",
        password=data.get("password"),
        reason=data.get("reason"),
    )
    raw_ids = data.get("product_ids")
    if raw_ids is None and data.get("product_id") is not None:
        raw_ids = [data.get("product_id")]
    if not isinstance(raw_ids, list) or not raw_ids:
        raise ValidationSecurityError("Indica al menos un producto para aprobar alta.")

    approved_ids = []
    for raw_id in raw_ids:
        pid = int(raw_id)
        prod = conn.execute("SELECT id, onboarding_approved FROM products WHERE id = ?", (pid,)).fetchone()
        if not prod:
            continue
        conn.execute("UPDATE products SET onboarding_approved = 1 WHERE id = ?", (pid,))
        record_audit(
            conn,
            user=user,
            entity_type="product",
            entity_id=pid,
            product_id=pid,
            field_name="onboarding_approved",
            old_value=int(prod["onboarding_approved"] or 0),
            new_value=1,
            reason=auth_info["reason"],
            on_behalf_of=auth_info["on_behalf_of"],
        )
        approved_ids.append(pid)

    conn.commit()
    trigger_recompute(conn)
    return json_ok({"ok": True, "approved_ids": approved_ids, "count": len(approved_ids)}, user)


# ---------------------------------------------------------------------------
# Estado técnico exclusivo del propietario del sistema (Kevin Reyna):
# Modo sandbox Odoo 19, conexiones externas solo lectura y fotos Google Drive
# ---------------------------------------------------------------------------

@admin_bp.route("/api/sandbox/odoo-log", methods=["GET"])
@auth_required("configuracion")
def get_sandbox_odoo_log():
    conn = get_db()
    user = g.current_user
    check_system_owner(user)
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
                "primary_source": photo_status.get("primary_source", "google_drive"),
                "mode": photo_status.get("mode", "solo_lectura_drive_ram"),
                "drive_folder_id": photo_status.get("drive_folder_id"),
                "drive_configured": bool(photo_status.get("drive_configured")),
                "drive_indexed_files": int(photo_status.get("drive_indexed_files", 0)),
                "drive_indexed_skus": int(photo_status.get("drive_indexed_skus", 0)),
                "drive_finish_files": int(photo_status.get("drive_finish_files", 0)),
                "drive_last_scan_at": photo_status.get("drive_last_scan_at"),
                "drive_photos": photo_status.get("drive_photos", {}),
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
# Conexiones externas 100% SOLO LECTURA y extracción en vivo (exclusivo Kevin)
# ---------------------------------------------------------------------------

@admin_bp.route("/api/sync/status", methods=["GET"])
@auth_required("configuracion")
def get_sync_status():
    """Devuelve el estado técnico de fuentes externas de solo lectura (exclusivo propietario técnico)."""
    conn = get_db()
    user = g.current_user
    check_system_owner(user)
    photo_st = get_photo_index().get_status()
    extra = (
        photo_st.get("drive_last_scan_at"),
        photo_st.get("drive_indexed_files"),
        photo_st.get("last_sync_at"),
        photo_st.get("local_last_scan_at"),
        photo_st.get("indexed_files"),
        photo_st.get("local_indexed_files"),
    )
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
    """Ejecuta extracción 100% SOLO LECTURA hacia la BD local (exclusivo propietario técnico)."""
    conn = get_db()
    user = g.current_user
    check_system_owner(user)

    data = request.get_json(silent=True) or {}
    include_drive = bool(data.get("include_drive_photos", True))
    include_local = bool(data.get("include_local_photos", True))
    include_github = bool(data.get("include_github_photos", True))

    db_path = current_app.config.get("DB_PATH")
    summary = sync_all_sources(
        db_path=db_path,
        triggered_by=user["username"],
        include_drive_photos=include_drive,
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
    can_edit = bool(get_field_access_for_user(conn, user, "characteristics_json")["editable"])

    def _build():
        rows = conn.execute(
            "SELECT * FROM characteristics_catalog ORDER BY active DESC, name ASC"
        ).fetchall()
        items = [dict(r) for r in rows]
        for it in items:
            it["active"] = bool(it["active"])
        return {"characteristics": items, "can_edit": can_edit}

    return cached_json_ok("config_characteristics", _build, user, conn=conn, extra_stamp=can_edit)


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
    can_edit = bool(get_field_access_for_user(conn, user, "top_subcategory_size")["editable"])

    def _build():
        rows = conn.execute(
            "SELECT * FROM top_subcategories ORDER BY category, name"
        ).fetchall()
        return {"subcategories": [dict(r) for r in rows], "can_edit": can_edit}

    return cached_json_ok("config_top_subcategories", _build, user, conn=conn, extra_stamp=can_edit)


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
    can_edit = bool(get_field_access_for_user(conn, user, "store_exceptions")["editable"])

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
        return {"exceptions": items, "stores": stores, "can_edit": can_edit}

    return cached_json_ok("config_store_exceptions", _build, user, conn=conn, extra_stamp=can_edit)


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


# ---------------------------------------------------------------------------
# Proveedores y condiciones comerciales reales (Paso 2 — Complemento 11 dic)
# ---------------------------------------------------------------------------

CREDIT_EVENT_LABEL_TO_TRIGGER: Dict[str, str] = {
    "Factura emitida": "factura",
    "Entregada a la fletera": "embarque",
    "Recibida en CEDIS": "recepcion",
    "Producción terminada": "produccion_terminada",
    "Día 28 del mes de la operación": "dia_28_mes",
}

VALID_CREDIT_TRIGGERS = {
    "orden",
    "embarque",
    "recepcion",
    "factura",
    "produccion_terminada",
    "dia_28_mes",
}


def _can_edit_suppliers(conn, user: Dict[str, Any]) -> bool:
    if is_system_owner(user) or user["role"] in ("compras", "direccion"):
        return True
    if get_field_access_for_user(conn, user, "supplier_payment_terms")["editable"]:
        return True
    if get_field_access_for_user(conn, user, "supplier_freight")["editable"]:
        return True
    return False


def _serialize_supplier_row(r: sqlite3.Row) -> Dict[str, Any]:
    d = dict(r)
    return {
        "id": d["id"],
        "code": d["code"],
        "name": d["name"],
        "sales_system_name": d.get("sales_system_name"),
        "legal_name": d.get("legal_name"),
        "contact_name": d.get("contact_name"),
        "rfc": d.get("rfc"),
        "email": d.get("email"),
        "phone": d.get("phone"),
        "supplier_type": d.get("supplier_type") or "Producto",
        "origin": d.get("origin"),
        "currency": d.get("currency"),
        "payment_advance_pct": d.get("payment_advance_pct"),
        "payment_delivery_pct": d.get("payment_delivery_pct"),
        "payment_credit_pct": d.get("payment_credit_pct"),
        "credit_days": d.get("credit_days"),
        "payment_trigger_event": d.get("payment_trigger_event"),
        "credit_event_label": d.get("credit_event_label"),
        "production_days_backup": d.get("production_days_backup"),
        "freight_pct": d.get("freight_pct"),
        "freight_days": d.get("freight_days"),
        "freight_certified": bool(d.get("freight_certified", 0)),
        "is_pending": (d.get("conditions_status") or "OK") == "Pendiente",
        "is_imported_without_currency": (
            str(d.get("origin") or "").strip().lower() == "importado"
            and not str(d.get("currency") or "").strip()
        ),
        "freight_not_certified": not bool(d.get("freight_certified", 0)),
        "measured_lead_time_days": d.get("measured_lead_time_days"),
        "container_cbm_capacity": d.get("container_cbm_capacity"),
        "conditions_status": d.get("conditions_status") or "OK",
        "notes": d.get("notes") or "",
        "active": bool(d.get("active", 1)),
    }


@admin_bp.route("/api/config/suppliers", methods=["GET"])
@auth_required("configuracion")
def list_suppliers():
    """Devuelve los proveedores reales de Paso 2 (`active = 1` por defecto = 69 oficiales), preservando NULL sin inventar."""
    conn = get_db()
    user = g.current_user
    include_inactive = request.args.get("include_inactive", "0").strip().lower() in ("1", "true", "si")
    can_edit = _can_edit_suppliers(conn, user)

    def _build():
        where_sql = "" if include_inactive else "WHERE active = 1"
        rows = conn.execute(
            f"""
            SELECT id, code, name, sales_system_name, legal_name, contact_name, rfc, email, phone,
                   supplier_type, origin, currency, payment_advance_pct, payment_delivery_pct,
                   payment_credit_pct, credit_days, payment_trigger_event, credit_event_label,
                   production_days_backup, freight_pct, freight_days, freight_certified,
                   measured_lead_time_days, container_cbm_capacity, conditions_status, notes, active
            FROM suppliers
            {where_sql}
            ORDER BY CASE WHEN conditions_status = 'Pendiente' THEN 1 ELSE 0 END, LOWER(name) ASC
            """
        ).fetchall()
        suppliers_out = [_serialize_supplier_row(r) for r in rows]
        counts = {
            "pending": sum(1 for s in suppliers_out if s["is_pending"]),
            "imported_without_currency": sum(1 for s in suppliers_out if s["is_imported_without_currency"]),
            "freight_not_certified": sum(1 for s in suppliers_out if s["freight_not_certified"]),
            "total": len(suppliers_out),
        }
        return {
            "suppliers": suppliers_out,
            "total": len(suppliers_out),
            "counts": counts,
            "can_edit": can_edit,
            "credit_event_options": list(CREDIT_EVENT_LABEL_TO_TRIGGER.keys()),
        }

    return cached_json_ok(
        f"config_suppliers:{int(include_inactive)}",
        _build,
        user,
        conn=conn,
        extra_stamp=can_edit,
    )


def _opt_float(val: Any, field_label: str) -> Any:
    if val is None or str(val).strip() == "":
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        raise ValidationSecurityError(f"Valor numérico inválido para {field_label}.")


def _opt_int(val: Any, field_label: str) -> Any:
    if val is None or str(val).strip() == "":
        return None
    try:
        return int(round(float(val)))
    except (ValueError, TypeError):
        raise ValidationSecurityError(f"Valor entero inválido para {field_label}.")


def _opt_str(val: Any) -> Any:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


@admin_bp.route("/api/config/suppliers", methods=["POST"])
@auth_required("configuracion")
def save_supplier():
    """Actualiza y/o certifica condiciones comerciales de un proveedor (protegido: contraseña + motivo)."""
    conn = get_db()
    user = g.current_user
    if not _can_edit_suppliers(conn, user):
        raise PermissionDeniedError(
            "Tu rol no tiene permiso para editar condiciones comerciales de proveedores."
        )

    data = request.get_json(silent=True) or {}
    if not verify_personal_password(user, data.get("password")):
        raise AuthenticationFailedError("Contraseña personal incorrecta para editar proveedor.")
    cleaned_reason = validate_reason(data.get("reason"))

    sup_id = data.get("id")
    if not sup_id:
        raise ValidationSecurityError("Falta el identificador del proveedor (id).")

    existing = conn.execute("SELECT * FROM suppliers WHERE id = ?", (int(sup_id),)).fetchone()
    if not existing:
        raise ValidationSecurityError("Proveedor no encontrado.")
    ex = dict(existing)

    # Normalizar y validar campos preservando NULL (0 datos inventados)
    supplier_type = _opt_str(data.get("supplier_type")) if "supplier_type" in data else ex.get("supplier_type")
    supplier_type = supplier_type or "Producto"
    if supplier_type not in ("Producto", "Servicio"):
        raise ValidationSecurityError("Tipo de proveedor inválido: usa Producto o Servicio.")

    origin = _opt_str(data.get("origin")) if "origin" in data else ex.get("origin")
    if origin is not None:
        origin = origin.lower()
        if origin not in ("nacional", "importado"):
            raise ValidationSecurityError("Origen inválido: usa nacional, importado o vacío.")

    currency = _opt_str(data.get("currency")) if "currency" in data else ex.get("currency")
    if currency is not None:
        currency = currency.upper()
        if currency not in ("MXN", "USD"):
            raise ValidationSecurityError("Moneda inválida: usa MXN, USD o vacío.")

    adv = _opt_float(data.get("payment_advance_pct"), "% Anticipo") if "payment_advance_pct" in data else ex.get("payment_advance_pct")
    deliv = _opt_float(data.get("payment_delivery_pct"), "% Liquidación") if "payment_delivery_pct" in data else ex.get("payment_delivery_pct")
    cred = _opt_float(data.get("payment_credit_pct"), "% Crédito") if "payment_credit_pct" in data else ex.get("payment_credit_pct")
    credit_days = _opt_int(data.get("credit_days"), "Días de crédito") if "credit_days" in data else ex.get("credit_days")
    prod_backup = _opt_int(data.get("production_days_backup"), "Días de producción respaldo") if "production_days_backup" in data else ex.get("production_days_backup")
    freight_pct = _opt_float(data.get("freight_pct"), "% Gastos de traída") if "freight_pct" in data else ex.get("freight_pct")
    freight_days = _opt_int(data.get("freight_days"), "Días de flete") if "freight_days" in data else ex.get("freight_days")
    freight_certified = (
        (1 if data.get("freight_certified") else 0)
        if "freight_certified" in data
        else int(ex.get("freight_certified") or 0)
    )

    for lbl, num_val in (
        ("% Anticipo", adv),
        ("% Liquidación", deliv),
        ("% Crédito", cred),
        ("Días de crédito", credit_days),
        ("Días prod. respaldo", prod_backup),
        ("% Gastos de traída", freight_pct),
        ("Días de flete", freight_days),
    ):
        if num_val is not None and num_val < 0:
            raise ValidationSecurityError(f"{lbl} no puede ser negativo.")

    credit_event_label = (
        _opt_str(data.get("credit_event_label"))
        if "credit_event_label" in data
        else ex.get("credit_event_label")
    )
    if "payment_trigger_event" in data:
        trigger = _opt_str(data.get("payment_trigger_event"))
        if trigger is not None and trigger not in VALID_CREDIT_TRIGGERS:
            raise ValidationSecurityError(f"Evento de crédito inválido: {trigger}")
    elif "credit_event_label" in data:
        trigger = CREDIT_EVENT_LABEL_TO_TRIGGER.get(credit_event_label or "", None)
    else:
        trigger = ex.get("payment_trigger_event")

    conditions_status = (
        _opt_str(data.get("conditions_status"))
        if "conditions_status" in data
        else (ex.get("conditions_status") or "OK")
    )
    if conditions_status not in ("OK", "Pendiente"):
        raise ValidationSecurityError("Validación inválida: usa OK o Pendiente.")

    if conditions_status == "OK":
        if adv is None or deliv is None or cred is None:
            raise ValidationSecurityError(
                "Para marcar condiciones como OK debes capturar % Anticipo, % Liquidación y % Crédito (o dejar Validación en Pendiente)."
            )
        if round(adv + deliv + cred, 2) != 100.0:
            raise ValidationSecurityError(
                f"La suma de % Anticipo + % Liquidación + % Crédito debe ser 100% (actual: {round(adv + deliv + cred, 2)}%)."
            )

    sales_system_name = _opt_str(data.get("sales_system_name")) if "sales_system_name" in data else ex.get("sales_system_name")
    legal_name = _opt_str(data.get("legal_name")) if "legal_name" in data else ex.get("legal_name")
    contact_name = _opt_str(data.get("contact_name")) if "contact_name" in data else ex.get("contact_name")
    rfc = _opt_str(data.get("rfc")) if "rfc" in data else ex.get("rfc")
    email_sup = _opt_str(data.get("email")) if "email" in data else ex.get("email")
    phone_sup = _opt_str(data.get("phone")) if "phone" in data else ex.get("phone")
    notes = str(data.get("notes") or "").strip() if "notes" in data else (ex.get("notes") or "")

    # Actualizar marcas de certificación si corresponde
    try:
        cert_map = json.loads(ex.get("certified_fields_json") or "{}")
        if not isinstance(cert_map, dict):
            cert_map = {}
    except Exception:
        cert_map = {}
    if freight_certified:
        cert_map["freight"] = {"by": user["username"], "at": now_iso()}
    elif "freight_certified" in data and not freight_certified:
        cert_map.pop("freight", None)

    conn.execute(
        """
        UPDATE suppliers
        SET sales_system_name = ?, legal_name = ?, contact_name = ?, rfc = ?,
            email = ?, phone = ?, supplier_type = ?, origin = ?, currency = ?,
            payment_advance_pct = ?, payment_delivery_pct = ?, payment_credit_pct = ?,
            credit_days = ?, payment_trigger_event = ?, credit_event_label = ?,
            production_days_backup = ?, freight_pct = ?, freight_days = ?,
            freight_certified = ?, conditions_status = ?, notes = ?,
            certified_fields_json = ?
        WHERE id = ?
        """,
        (
            sales_system_name,
            legal_name,
            contact_name,
            rfc,
            email_sup,
            phone_sup,
            supplier_type,
            origin,
            currency,
            adv,
            deliv,
            cred,
            credit_days,
            trigger,
            credit_event_label,
            prod_backup,
            freight_pct,
            freight_days,
            freight_certified,
            conditions_status,
            notes,
            json.dumps(cert_map, ensure_ascii=False),
            int(sup_id),
        ),
    )

    old_audit = {
        "origin": ex.get("origin"),
        "currency": ex.get("currency"),
        "payment": [ex.get("payment_advance_pct"), ex.get("payment_delivery_pct"), ex.get("payment_credit_pct")],
        "credit_days": ex.get("credit_days"),
        "credit_event_label": ex.get("credit_event_label"),
        "production_days_backup": ex.get("production_days_backup"),
        "freight_pct": ex.get("freight_pct"),
        "freight_days": ex.get("freight_days"),
        "freight_certified": bool(ex.get("freight_certified", 0)),
        "conditions_status": ex.get("conditions_status"),
    }
    new_audit = {
        "origin": origin,
        "currency": currency,
        "payment": [adv, deliv, cred],
        "credit_days": credit_days,
        "credit_event_label": credit_event_label,
        "production_days_backup": prod_backup,
        "freight_pct": freight_pct,
        "freight_days": freight_days,
        "freight_certified": bool(freight_certified),
        "conditions_status": conditions_status,
    }
    record_audit(
        conn,
        user=user,
        entity_type="supplier",
        entity_id=int(sup_id),
        field_name="supplier_conditions",
        old_value=old_audit,
        new_value=new_audit,
        reason=cleaned_reason,
    )
    conn.commit()
    trigger_recompute(conn)

    fresh = conn.execute("SELECT * FROM suppliers WHERE id = ?", (int(sup_id),)).fetchone()
    return json_ok(
        {
            "ok": True,
            "supplier": _serialize_supplier_row(fresh) if fresh else None,
        },
        user,
    )
