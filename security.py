"""Seguridad, control de acceso estricto (RBAC), verificación de contraseña personal,
suplentes con vigencia, sanitización por rol y bitácora inalterable.

Cumple estrictamente la Decisión D3 y Prompt Maestro Sec. 5.
"""

from __future__ import annotations

import functools
import json
import re
import sqlite3
import uuid
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Set, Tuple

from werkzeug.security import check_password_hash, generate_password_hash

from db import now_iso, today_iso

# ---------------------------------------------------------------------------
# Roles válidos y etiquetas en español de México
# ---------------------------------------------------------------------------

ROLES: Tuple[str, ...] = (
    "direccion",
    "compras",
    "gerente_comercial",
    "gerente_tienda",
    "almacen",
    "administrador",
    "asesor_ventas",
)

ROLE_LABELS: Dict[str, str] = {
    "direccion": "Dirección",
    "compras": "Compras",
    "gerente_comercial": "Gerente comercial",
    "gerente_tienda": "Gerente de tienda",
    "almacen": "Almacén",
    "administrador": "Administrador del sistema",
    "asesor_ventas": "Asesor de ventas",
}


# ---------------------------------------------------------------------------
# Excepciones de seguridad con código HTTP explícito
# ---------------------------------------------------------------------------

class SecurityError(Exception):
    status_code: int = 403

    def __init__(self, message: str, status_code: Optional[int] = None, code: str = "security_error"):
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code
        self.code = code


class PermissionDeniedError(SecurityError):
    status_code = 403

    def __init__(self, message: str = "No tienes permiso para realizar esta acción."):
        super().__init__(message, status_code=403, code="permission_denied")


class AuthenticationFailedError(SecurityError):
    status_code = 401

    def __init__(self, message: str = "Contraseña personal incorrecta."):
        super().__init__(message, status_code=401, code="invalid_password")


class ValidationSecurityError(SecurityError):
    status_code = 400

    def __init__(self, message: str = "Motivo obligatorio de una línea."):
        super().__init__(message, status_code=400, code="validation_error")


# ---------------------------------------------------------------------------
# Matriz estricta de campos, niveles de celda y acciones
# ---------------------------------------------------------------------------
# Niveles de celda (Prompt Maestro Sec. 5):
# - 'bloqueada': viene de Odoo (ventas, existencias, por llegar). Nunca editable en panel.
# - 'normal': doble clic o Enter; queda en bitácora sin pedir contraseña.
# - 'protegida': muestra candado; exige contraseña personal + motivo de una línea.

LOCKED_FIELDS: Set[str] = {
    "sales_history",
    "sales_6m",
    "sales_avg_monthly",
    "inventory_cedis",
    "inventory_stores",
    "available_today",
    "on_the_way_inventory",
    "total_to_sell",
    "coverage_months",
    "reserved_qty",
    "days_on_floor",
}

# field_name -> {"level": "normal"|"protegida", "roles": {roles permitidos}, "delegable_from": role|None}
FIELD_PERMISSIONS: Dict[str, Dict[str, Any]] = {
    # Resurtido / Compras
    "manual_order_qty": {
        "level": "normal",
        "roles": {"compras", "direccion"},
        "delegable_from": "direccion",
    },
    "min_order_qty": {
        "level": "normal",
        "roles": {"compras"},
        "delegable_from": None,
    },
    "order_multiple": {
        "level": "normal",
        "roles": {"compras"},
        "delegable_from": None,
    },
    "supplier_sku": {
        "level": "normal",
        "roles": {"compras"},
        "delegable_from": None,
    },
    "dimensions": {
        "level": "normal",
        "roles": {"compras"},
        "delegable_from": None,
    },
    "simplified_min_qty": {
        "level": "normal",
        "roles": {"compras", "direccion"},
        "delegable_from": "direccion",
    },
    "simplified_max_qty": {
        "level": "normal",
        "roles": {"compras", "direccion"},
        "delegable_from": "direccion",
    },
    # Maestros protegidos (Compras)
    "cost": {
        "level": "protegida",
        "roles": {"compras"},
        "delegable_from": None,
    },
    "list_price": {
        "level": "protegida",
        "roles": {"compras", "gerente_comercial"},
        "delegable_from": "gerente_comercial",
    },
    "cbm": {
        "level": "protegida",
        "roles": {"compras"},
        "delegable_from": None,
    },
    "production_days": {
        "level": "protegida",
        "roles": {"compras"},
        "delegable_from": None,
    },
    "supplier_payment_terms": {
        "level": "protegida",
        "roles": {"compras"},
        "delegable_from": None,
    },
    "supplier_freight": {
        "level": "protegida",
        "roles": {"compras"},
        "delegable_from": None,
    },
    "product_certify": {
        "level": "protegida",
        "roles": {"compras", "gerente_comercial", "direccion"},
        "delegable_from": "direccion",
    },
    # Gerente comercial (descuentos, exhibición, estatus, formato, ciudad, Top manual, sustituye a, picos)
    "manual_discount_pct": {
        "level": "normal",
        "roles": {"gerente_comercial"},
        "delegable_from": "gerente_comercial",
    },
    "characteristics_json": {
        "level": "normal",
        "roles": {"gerente_comercial"},
        "delegable_from": "gerente_comercial",
    },
    "set_number": {
        "level": "normal",
        "roles": {"gerente_comercial", "compras"},
        "delegable_from": "gerente_comercial",
    },
    "set_role": {
        "level": "normal",
        "roles": {"gerente_comercial", "compras"},
        "delegable_from": "gerente_comercial",
    },
    "set_qty_per_set": {
        "level": "normal",
        "roles": {"gerente_comercial", "compras"},
        "delegable_from": "gerente_comercial",
    },
    "status": {
        "level": "protegida",
        "roles": {"gerente_comercial"},
        "delegable_from": "gerente_comercial",
    },
    "allowed_formats_json": {
        "level": "protegida",
        "roles": {"gerente_comercial"},
        "delegable_from": "gerente_comercial",
    },
    "allowed_cities_json": {
        "level": "protegida",
        "roles": {"gerente_comercial"},
        "delegable_from": "gerente_comercial",
    },
    "store_exceptions": {
        "level": "protegida",
        "roles": {"gerente_comercial"},
        "delegable_from": "gerente_comercial",
    },
    "is_top_manual": {
        "level": "protegida",
        "roles": {"gerente_comercial"},
        "delegable_from": "gerente_comercial",
    },
    "replaces_product_id": {
        "level": "protegida",
        "roles": {"gerente_comercial"},
        "delegable_from": "gerente_comercial",
    },
    "peak_classification": {
        "level": "protegida",
        "roles": {"gerente_comercial"},
        "delegable_from": "gerente_comercial",
    },
    # Dirección (parámetros)
    "parameters": {
        "level": "protegida",
        "roles": {"direccion"},
        "delegable_from": "direccion",
    },
    "top_subcategory_size": {
        "level": "protegida",
        "roles": {"direccion"},
        "delegable_from": "direccion",
    },
    # Comentarios y tareas
    "comments": {
        "level": "normal",
        "roles": {"direccion", "compras", "gerente_comercial", "gerente_tienda", "almacen"},
        "delegable_from": None,
    },
}

# Acciones de flujo (aprobaciones, programaciones, traslados, admin)
ACTION_PERMISSIONS: Dict[str, Dict[str, Any]] = {
    # Pedidos de compra (10.1)
    "proposal_submit": {
        "protected": False,
        "roles": {"compras", "direccion"},
        "delegable_from": None,
    },
    "proposal_decide": {
        "protected": True,
        "roles": {"direccion"},
        "delegable_from": "direccion",
    },
    "po_cancel": {
        "protected": True,
        "roles": {"compras", "direccion"},
        "delegable_from": "direccion",
    },
    "po_request_date": {
        "protected": False,
        "roles": {"compras", "direccion"},
        "delegable_from": "direccion",
    },
    # Presupuesto
    "budget_apply_simulator": {
        "protected": True,
        "roles": {"direccion"},
        "delegable_from": "direccion",
    },
    # Promociones y descuentos (10.2)
    "discount_batch_schedule": {
        "protected": True,
        "roles": {"gerente_comercial"},
        "delegable_from": "gerente_comercial",
    },
    "discount_batch_apply": {
        "protected": True,
        "roles": {"gerente_comercial"},
        "delegable_from": "gerente_comercial",
    },
    "discount_batch_cancel": {
        "protected": True,
        "roles": {"gerente_comercial"},
        "delegable_from": "gerente_comercial",
    },
    "rezagado_clock_control": {
        "protected": True,
        "roles": {"gerente_comercial"},
        "delegable_from": "gerente_comercial",
    },
    # Tiendas e intercambios (10.3)
    "exchange_submit": {
        "protected": False,
        "roles": {"gerente_tienda", "gerente_comercial"},
        "delegable_from": "gerente_comercial",
    },
    "exchange_approve": {
        "protected": True,
        "roles": {"gerente_comercial"},
        "delegable_from": "gerente_comercial",
    },
    "store_move_floor": {
        "protected": False,
        "roles": {"gerente_tienda", "almacen", "gerente_comercial"},
        "delegable_from": None,
    },
    "stockout_notice": {
        "protected": False,
        "roles": {"gerente_tienda", "gerente_comercial"},
        "delegable_from": None,
    },
    "store_capacity_edit": {
        "protected": False,
        "roles": {"gerente_tienda", "gerente_comercial", "direccion"},
        "delegable_from": None,
    },
    # Ciclo de vida / Alta de producto
    "product_create": {
        "protected": False,
        "roles": {"compras", "gerente_comercial", "direccion"},
        "delegable_from": None,
    },
    "product_onboarding_approve": {
        "protected": True,
        "roles": {"direccion"},
        "delegable_from": "direccion",
    },
    # Administración
    "admin_manage_users": {
        "protected": True,
        "roles": {"administrador"},
        "delegable_from": None,
    },
    "admin_manage_delegates": {
        "protected": True,
        "roles": {"administrador", "direccion", "gerente_comercial"},
        "delegable_from": None,
    },
    "import_excel": {
        "protected": True,
        "roles": {"compras", "direccion", "administrador"},
        "delegable_from": "direccion",
    },
}

# Espacios accesibles por rol
SPACE_ACCESS: Dict[str, Set[str]] = {
    "inicio": {"direccion", "compras", "gerente_comercial", "gerente_tienda", "almacen", "administrador"},
    "panel_maestro": {"direccion", "compras", "gerente_comercial", "gerente_tienda", "almacen", "administrador"},
    "presupuesto": {"direccion", "compras", "gerente_comercial", "almacen", "administrador"},
    "promociones": {"direccion", "compras", "gerente_comercial", "gerente_tienda", "almacen", "administrador"},
    "tiendas": {"direccion", "compras", "gerente_comercial", "gerente_tienda", "almacen", "administrador"},
    "analisis": {"direccion", "compras", "gerente_comercial", "almacen", "administrador"},
    "configuracion": {"direccion", "compras", "gerente_comercial", "almacen", "administrador"},
}


# ---------------------------------------------------------------------------
# Contraseñas (PBKDF2 vía werkzeug.security)
# ---------------------------------------------------------------------------

def hash_password(plain_password: str) -> str:
    return generate_password_hash(plain_password, method="pbkdf2:sha256", salt_length=16)


def verify_personal_password(user: Dict[str, Any], plain_password: Optional[str]) -> bool:
    if not user or not plain_password:
        return False
    stored_hash = user.get("password_hash") or ""
    if not stored_hash:
        return False
    return check_password_hash(stored_hash, str(plain_password))


# ---------------------------------------------------------------------------
# Usuarios y suplentes
# ---------------------------------------------------------------------------

def get_user_by_id(conn: sqlite3.Connection, user_id: int) -> Optional[Dict[str, Any]]:
    row = conn.execute(
        """
        SELECT u.*, s.code AS store_code, s.name AS store_name, s.format AS store_format, s.city AS store_city
        FROM users u
        LEFT JOIN stores s ON s.id = u.store_id
        WHERE u.id = ?
        """,
        (user_id,),
    ).fetchone()
    return dict(row) if row else None


def get_user_by_username(conn: sqlite3.Connection, username: str) -> Optional[Dict[str, Any]]:
    cleaned = (username or "").strip().lower()
    if not cleaned:
        return None
    row = conn.execute(
        """
        SELECT u.*, s.code AS store_code, s.name AS store_name, s.format AS store_format, s.city AS store_city
        FROM users u
        LEFT JOIN stores s ON s.id = u.store_id
        WHERE LOWER(u.username) = ?
           OR (u.alt_email IS NOT NULL AND u.alt_email <> '' AND LOWER(u.alt_email) = ?)
        ORDER BY u.active DESC, u.id ASC
        LIMIT 1
        """,
        (cleaned, cleaned),
    ).fetchone()
    return dict(row) if row else None


def public_user_view(user: Dict[str, Any], active_delegations: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Devuelve representación pública del usuario sin `password_hash`."""
    role = user["role"]
    allowed_spaces = sorted(k for k, roles in SPACE_ACCESS.items() if role in roles)
    return {
        "id": user["id"],
        "username": user["username"],
        "full_name": user["full_name"],
        "email": user.get("email", ""),
        "alt_email": user.get("alt_email"),
        "role": role,
        "role_label": ROLE_LABELS.get(role, role),
        "store_id": user.get("store_id"),
        "store_code": user.get("store_code"),
        "store_name": user.get("store_name"),
        "active": bool(user.get("active", 1)),
        "allowed_spaces": allowed_spaces,
        "active_delegations": active_delegations or [],
    }


def get_active_delegations(
    conn: sqlite3.Connection,
    user_id: int,
    as_of_date: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Lista las suplencias vigentes del usuario en la fecha indicada."""
    ref_date = as_of_date or today_iso()
    rows = conn.execute(
        """
        SELECT d.*, u.username AS delegator_username, u.full_name AS delegator_full_name
        FROM approval_delegates d
        JOIN users u ON u.id = d.delegator_user_id
        WHERE d.delegate_user_id = ?
          AND d.active = 1
          AND d.start_date <= ?
          AND d.end_date >= ?
        ORDER BY d.id DESC
        """,
        (user_id, ref_date, ref_date),
    ).fetchall()
    return [dict(r) for r in rows]


def resolve_effective_authority(
    conn: sqlite3.Connection,
    user: Dict[str, Any],
    allowed_roles: Set[str],
    delegable_from: Optional[str] = None,
    as_of_date: Optional[str] = None,
    *,
    active_delegations: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[bool, Optional[str]]:
    """Determina si el usuario tiene permiso directo o por suplencia vigente.

    Retorna `(autorizado, on_behalf_of_username)`.
    """
    check_panel_access(user)
    if user["role"] in allowed_roles:
        return True, None
    if delegable_from and delegable_from in allowed_roles:
        delegations = (
            active_delegations
            if active_delegations is not None
            else get_active_delegations(conn, user["id"], as_of_date=as_of_date)
        )
        for d in delegations:
            if d["scope_role"] == delegable_from:
                return True, d["delegator_username"]
    return False, None


# ---------------------------------------------------------------------------
# Verificaciones estrictas de acceso
# ---------------------------------------------------------------------------

def check_panel_access(user: Optional[Dict[str, Any]]) -> None:
    """Bloquea a usuarios inactivos o con rol `asesor_ventas` (403)."""
    if not user:
        raise AuthenticationFailedError("Sesión no iniciada.")
    if not user.get("active", 1):
        raise PermissionDeniedError("Usuario desactivado.")
    if user.get("role") == "asesor_ventas":
        raise PermissionDeniedError(
            "Acceso denegado: el rol Asesor de ventas no tiene acceso al Panel Maestro."
        )


def check_space_access(user: Dict[str, Any], space: str) -> None:
    """Valida que el rol tenga acceso al espacio solicitado."""
    check_panel_access(user)
    allowed = SPACE_ACCESS.get(space)
    if not allowed or user["role"] not in allowed:
        raise PermissionDeniedError(
            f"Tu rol ({ROLE_LABELS.get(user['role'], user['role'])}) no tiene acceso a {space}."
        )


def check_store_scope(user: Dict[str, Any], target_store_id: int) -> None:
    """Si el usuario es `gerente_tienda`, exige que la operación sea sobre su propia tienda."""
    check_panel_access(user)
    if user["role"] == "gerente_tienda":
        if not user.get("store_id") or int(user["store_id"]) != int(target_store_id):
            raise PermissionDeniedError(
                "Solo puedes consultar y operar sobre tu propia tienda."
            )


def get_field_access_for_user(
    conn: sqlite3.Connection,
    user: Dict[str, Any],
    field_name: str,
    *,
    active_delegations: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Indica si una celda es bloqueada, editable normal, protegida o solo lectura para este usuario."""
    check_panel_access(user)
    if field_name in LOCKED_FIELDS:
        return {"editable": False, "level": "bloqueada", "requires_password": False}
    spec = FIELD_PERMISSIONS.get(field_name)
    if not spec:
        return {"editable": False, "level": "solo_lectura", "requires_password": False}
    ok, on_behalf = resolve_effective_authority(
        conn,
        user,
        spec["roles"],
        delegable_from=spec.get("delegable_from"),
        active_delegations=active_delegations,
    )
    if not ok:
        return {"editable": False, "level": "solo_lectura", "requires_password": False}
    level = spec["level"]
    return {
        "editable": True,
        "level": level,
        "requires_password": level == "protegida",
        "on_behalf_of": on_behalf,
    }


def get_role_capabilities_matrix(conn: sqlite3.Connection, user: Dict[str, Any]) -> Dict[str, Any]:
    """Devuelve al frontend la matriz exacta de campos editables/protegidos y acciones permitidas.

    Precarga `approval_delegates` una sola vez (evita N+1 de ~40 consultas por login / `/api/me`).
    """
    check_panel_access(user)
    delegations = get_active_delegations(conn, user["id"])
    fields: Dict[str, Dict[str, Any]] = {}
    for fname in LOCKED_FIELDS:
        fields[fname] = {"editable": False, "level": "bloqueada", "requires_password": False}
    for fname in FIELD_PERMISSIONS:
        fields[fname] = get_field_access_for_user(conn, user, fname, active_delegations=delegations)
    actions: Dict[str, Dict[str, Any]] = {}
    for aname, spec in ACTION_PERMISSIONS.items():
        ok, on_behalf = resolve_effective_authority(
            conn,
            user,
            spec["roles"],
            delegable_from=spec.get("delegable_from"),
            active_delegations=delegations,
        )
        actions[aname] = {
            "allowed": ok,
            "requires_password": bool(spec["protected"]) if ok else False,
            "on_behalf_of": on_behalf,
        }
    return {
        "role": user["role"],
        "role_label": ROLE_LABELS.get(user["role"], user["role"]),
        "store_id": user.get("store_id"),
        "spaces": sorted(k for k, roles in SPACE_ACCESS.items() if user["role"] in roles),
        "fields": fields,
        "actions": actions,
    }


def validate_reason(reason: Optional[str]) -> str:
    """Exige un motivo de una línea no vacío para celdas protegidas y aprobaciones."""
    cleaned = " ".join((reason or "").splitlines()).strip()
    if not cleaned:
        raise ValidationSecurityError("Se requiere un motivo de una línea para completar esta acción.")
    if len(cleaned) > 280:
        cleaned = cleaned[:280]
    return cleaned


def authorize_field_edit(
    conn: sqlite3.Connection,
    user: Dict[str, Any],
    field_name: str,
    *,
    password: Optional[str] = None,
    reason: Optional[str] = None,
    as_of_date: Optional[str] = None,
) -> Dict[str, Any]:
    """Autoriza la edición de un campo. Exige contraseña personal + motivo si es celda protegida."""
    check_panel_access(user)
    if field_name in LOCKED_FIELDS:
        raise PermissionDeniedError(
            f"El campo '{field_name}' proviene de Odoo y está bloqueado en el panel."
        )
    spec = FIELD_PERMISSIONS.get(field_name)
    if not spec:
        raise PermissionDeniedError(f"El campo '{field_name}' no es editable desde el panel.")

    ok, on_behalf_of = resolve_effective_authority(
        conn, user, spec["roles"], delegable_from=spec.get("delegable_from"), as_of_date=as_of_date
    )
    if not ok:
        raise PermissionDeniedError(
            f"Tu rol ({ROLE_LABELS.get(user['role'], user['role'])}) no puede editar '{field_name}'."
        )

    cleaned_reason = (reason or "").strip()
    if spec["level"] == "protegida":
        if not verify_personal_password(user, password):
            raise AuthenticationFailedError("Contraseña personal incorrecta para celda protegida.")
        cleaned_reason = validate_reason(reason)

    return {
        "authorized": True,
        "level": spec["level"],
        "on_behalf_of": on_behalf_of,
        "reason": cleaned_reason,
    }


def authorize_action(
    conn: sqlite3.Connection,
    user: Dict[str, Any],
    action_name: str,
    *,
    password: Optional[str] = None,
    reason: Optional[str] = None,
    target_store_id: Optional[int] = None,
    as_of_date: Optional[str] = None,
) -> Dict[str, Any]:
    """Autoriza una acción de flujo (aprobaciones, programaciones, traslados, administración)."""
    check_panel_access(user)
    spec = ACTION_PERMISSIONS.get(action_name)
    if not spec:
        raise PermissionDeniedError(f"Acción no reconocida o no permitida: {action_name}")

    ok, on_behalf_of = resolve_effective_authority(
        conn, user, spec["roles"], delegable_from=spec.get("delegable_from"), as_of_date=as_of_date
    )
    if not ok:
        raise PermissionDeniedError(
            f"Tu rol ({ROLE_LABELS.get(user['role'], user['role'])}) no tiene permiso para '{action_name}'."
        )

    if target_store_id is not None:
        check_store_scope(user, target_store_id)

    cleaned_reason = (reason or "").strip()
    if spec["protected"]:
        if not verify_personal_password(user, password):
            raise AuthenticationFailedError("Contraseña personal incorrecta para confirmar esta acción.")
        cleaned_reason = validate_reason(reason)

    return {
        "authorized": True,
        "protected": bool(spec["protected"]),
        "on_behalf_of": on_behalf_of,
        "reason": cleaned_reason,
    }


# ---------------------------------------------------------------------------
# Bitácora 100% inalterable
# ---------------------------------------------------------------------------

def _serialize_audit_val(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, (dict, list)):
        return json.dumps(val, ensure_ascii=False)
    return str(val)


def record_audit(
    conn: sqlite3.Connection,
    *,
    user: Dict[str, Any],
    entity_type: str,
    field_name: str,
    old_value: Any,
    new_value: Any,
    reason: str = "",
    product_id: Optional[int] = None,
    entity_id: Optional[int] = None,
    on_behalf_of: Optional[str] = None,
    batch_group_id: Optional[str] = None,
) -> int:
    """Inserta un registro inalterable en `audit_log`.

    Cuando actúa un suplente, `username` queda con el nombre del suplente (quien aprobó)
    y `on_behalf_of` guarda el titular al que suple.
    """
    cur = conn.execute(
        """
        INSERT INTO audit_log (
            product_id, entity_type, entity_id, field_name,
            old_value, new_value, user_id, username, user_role,
            on_behalf_of, reason, batch_group_id, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            product_id,
            entity_type,
            entity_id,
            field_name,
            _serialize_audit_val(old_value),
            _serialize_audit_val(new_value),
            user.get("id"),
            user.get("username", "sistema"),
            user.get("role", "sistema"),
            on_behalf_of,
            reason,
            batch_group_id,
            now_iso(),
        ),
    )
    return int(cur.lastrowid)


def record_bulk_audit(
    conn: sqlite3.Connection,
    *,
    user: Dict[str, Any],
    entries: Iterable[Dict[str, Any]],
    reason: str,
    on_behalf_of: Optional[str] = None,
) -> Tuple[str, List[int]]:
    """Registra una edición en bloque: 1 renglón por producto en `audit_log` con el mismo `batch_group_id`."""
    group_id = str(uuid.uuid4())
    ids: List[int] = []
    for entry in entries:
        row_id = record_audit(
            conn,
            user=user,
            entity_type=entry.get("entity_type", "product"),
            entity_id=entry.get("entity_id"),
            product_id=entry.get("product_id"),
            field_name=entry["field_name"],
            old_value=entry.get("old_value"),
            new_value=entry.get("new_value"),
            reason=reason,
            on_behalf_of=on_behalf_of,
            batch_group_id=group_id,
        )
        ids.append(row_id)
    return group_id, ids


# ---------------------------------------------------------------------------
# Sanitizador estricto en servidor para `gerente_tienda` (D3)
# ---------------------------------------------------------------------------

FORBIDDEN_KEYS_GERENTE_TIENDA: Set[str] = {
    # Costos y precios de compra
    "cost",
    "costo",
    "unit_cost",
    "supplier_cost",
    "landed_cost",
    "landed_unit_cost",
    "costo_puesto",
    "order_cost",
    "order_cost_landed",
    "cost_total",
    "total_cost",
    "total_cost_landed",
    "inventory_cost",
    "cedis_cost",
    "overstock_cost",
    "purchase_price",
    "precio_compra",
    "freight_pct",
    "freight_cost",
    "gmroi",
    # Márgenes y markup
    "margin",
    "margen",
    "margin_pct",
    "margin_current_pct",
    "margin_suggested_pct",
    "margin_after_pct",
    "margin_12m",
    "margin_generated",
    "margin_generated_12m",
    "gross_margin",
    "markup",
    "min_margin_pct",
    # Presupuesto y pagos a proveedores
    "budget",
    "presupuesto",
    "budget_cap",
    "budget_used",
    "budget_used_pct",
    "budget_available",
    "budget_committed",
    "budget_in_progress",
    "out_of_budget",
    "out_of_budget_lines_count",
    "payment_schedule",
    "payment_advance_pct",
    "payment_delivery_pct",
    "payment_credit_pct",
    "credit_days",
    "liberation_amount_cost",
    "money_tied_up",
    "dinero_detenido",
    # Órdenes abiertas a costo
    "open_po_cost",
    "overdue_po_cost",
    # Claves adicionales de análisis/cálculo sensibles o de otras tiendas
    "costs_without_iva",
    "why_replenish",
    "best_store_name",
    "inventory_cost_to_move_mxn",
    "avg_margin_before_pct",
    "avg_margin_after_pct",
    "total_inventory_cost",
    "total_order_cost",
    "out_of_budget_top_cost",
}

FORBIDDEN_KEY_SUBSTRINGS: Tuple[str, ...] = (
    "costo",
    "cost_",
    "_cost",
    "costs_",
    "_costs",
    "margen",
    "margin",
    "presupuesto",
    "budget",
    "markup",
    "gmroi",
)

PER_STORE_DICT_KEYS: Set[str] = {
    "stores_detail",
    "by_store",
    "store_stock",
    "inventory_by_store",
    "exhibition_by_store",
    "exhibition_status_by_store",
    "exhibition_status_by_store_id",
    "days_on_floor_by_store",
    "pieces_per_month_by_store",
    "sales_by_store",
    "per_store_sales",
    "store_states",
    "per_store",
    "stores_status",
}

PER_STORE_LIST_KEYS: Set[str] = PER_STORE_DICT_KEYS.union(
    {
        "stores",
        "locations",
        "inventory_breakdown",
        "inventory_by_location",
        "store_performance",
        "exhibition",
        "exhibition_stores_allowed",
        "exhibition_stores_on_floor",
        "missing_stores",
        "new_stores_rotating",
        "old_stores_rotating",
    }
)

TEXT_SANITIZE_KEYS: Set[str] = {
    "why_discount",
    "why_replenish",
    "reason",
    "detail",
    "analysis_short",
    "short_text",
    "full_text",
    "recommended_action",
    "summary",
    "note",
}

ALL_KNOWN_STORE_NAMES: Tuple[str, ...] = (
    "Casa Creata Bonampak",
    "Casa Creata",
    "Puerto Cancún",
    "Playa del Carmen",
    "Colosio",
    "Playa",
)

_PAREN_FIN_CLAUSE_RE = re.compile(
    r"\s*\([^)]*(?:margen|costo|cost|presupuesto|markup|gmroi)[^)]*\)",
    re.IGNORECASE,
)
_FIN_MARGIN_OUTSIDE_RE = re.compile(
    r"\s*[-–—:,;]?\s*margen(?:\s+estimado|\s+real|\s+neto)?\s+\d+(?:\.\d+)?%[^.;]*",
    re.IGNORECASE,
)
_SOBRE_COSTO_RE = re.compile(
    r"\s*sobre\s+costo(?:\s+de\s+proveedor|\s+proveedor|\s+puesto)?",
    re.IGNORECASE,
)
_COSTO_PREFIX_RE = re.compile(r"\bcosto\s*,\s*", re.IGNORECASE)
_COSTO_SUFFIX_RE = re.compile(r",\s*costo\b", re.IGNORECASE)
_COSTO_WORD_RE = re.compile(r"\bcosto\b", re.IGNORECASE)
_SPACE_PUNCT_RE = re.compile(r"\s+([.,;:])")
_MULTI_SPACE_RE = re.compile(r"\s{2,}")

# Filtro rápido precompilado: si un texto no coincide con ningún término sensible ni sucursal,
# se devuelve sin ejecutar sustituciones.
_FAST_TEXT_TRIGGER_RE = re.compile(
    r"margen|costo|cost|presupuesto|markup|gmroi|casa\s+creata|puerto\s+canc[uú]n|playa|colosio",
    re.IGNORECASE,
)


@functools.lru_cache(maxsize=2048)
def _is_forbidden_key(key: str) -> bool:
    k_low = key.lower()
    if k_low in FORBIDDEN_KEYS_GERENTE_TIENDA:
        return True
    for tok in FORBIDDEN_KEY_SUBSTRINGS:
        if tok in k_low:
            return True
    return False


@functools.lru_cache(maxsize=32)
def _get_store_text_patterns(own_store_name: str) -> Tuple[Tuple[re.Pattern, re.Pattern], ...]:
    own_low = own_store_name.strip().lower()
    patterns: List[Tuple[re.Pattern, re.Pattern]] = []
    for other in ALL_KNOWN_STORE_NAMES:
        if other.lower() == own_low or (own_low and other.lower() in own_low):
            continue
        esc = re.escape(other)
        patterns.append(
            (
                re.compile(rf";\s*en\s+{esc}\s+vendi[oó]\s+[^.;]+", re.IGNORECASE),
                re.compile(rf"\b{esc}\b", re.IGNORECASE),
            )
        )
    return tuple(patterns)


def _sanitize_text_for_store_manager(text: str, own_store_name: Optional[str]) -> str:
    """Elimina cláusulas de margen/costo/presupuesto y menciones a otras tiendas."""
    if not text or not _FAST_TEXT_TRIGGER_RE.search(text):
        return text

    out = _PAREN_FIN_CLAUSE_RE.sub("", text)
    out = _FIN_MARGIN_OUTSIDE_RE.sub("", out)
    out = _SOBRE_COSTO_RE.sub("", out)
    out = _COSTO_PREFIX_RE.sub("", out)
    out = _COSTO_SUFFIX_RE.sub("", out)
    out = _COSTO_WORD_RE.sub("dato maestro", out)

    for sales_re, name_re in _get_store_text_patterns(own_store_name or ""):
        out = sales_re.sub("; con rotación activa en otra sucursal", out)
        out = name_re.sub("otra sucursal", out)

    out = _SPACE_PUNCT_RE.sub(r"\1", out)
    out = _MULTI_SPACE_RE.sub(" ", out).strip()
    return out


def _store_matches_fast(
    key_or_item: Any,
    store_id: int,
    store_code_low: Optional[str],
    store_name_low: Optional[str],
    allowed_tokens: FrozenSet[str],
) -> bool:
    """True si la clave o dict pertenece a la tienda del gerente o a CEDIS."""
    if isinstance(key_or_item, dict):
        loc_type = key_or_item.get("location_type")
        if loc_type == "cedis":
            return True
        loc_code = key_or_item.get("location_code")
        if loc_code and str(loc_code).strip().lower() == "cedis":
            return True
        sid = key_or_item.get("store_id")
        if sid is not None:
            return int(sid) == store_id
        for k in ("store_code", "code", "store_name", "name", "location_name"):
            v = key_or_item.get(k)
            if v:
                vlow = str(v).strip().lower()
                if vlow in allowed_tokens or "cedis" in vlow:
                    return True
                if store_name_low and store_name_low in vlow:
                    return True
        if loc_type in ("store_floor", "store_warehouse"):
            return False
        if "store_code" in key_or_item or "store_name" in key_or_item or "location_name" in key_or_item:
            return False
        return True

    token = str(key_or_item).strip().lower()
    if token in allowed_tokens or "cedis" in token:
        return True
    if store_name_low and store_name_low in token:
        return True
    if store_code_low and token == store_code_low:
        return True
    return False


def _store_matches(key_or_item: Any, store_id: int, store_code: Optional[str], store_name: Optional[str]) -> bool:
    """Wrapper compatible hacia atrás sobre `_store_matches_fast`."""
    tokens = {str(store_id).lower(), "cedis"}
    sc_low = store_code.lower() if store_code else None
    sn_low = store_name.lower() if store_name else None
    if sc_low:
        tokens.add(sc_low)
    if sn_low:
        tokens.add(sn_low)
    return _store_matches_fast(key_or_item, int(store_id), sc_low, sn_low, frozenset(tokens))


def sanitize_payload_for_user(payload: Any, user: Optional[Dict[str, Any]]) -> Any:
    """Elimina en servidor costos, márgenes, presupuesto y otras tiendas para `gerente_tienda`.

    Implementación en una sola pasada (sin `copy.deepcopy` previo), manteniendo
    estrictamente todas las reglas de aislamiento de Decisión D3.
    """
    if not user or user.get("role") != "gerente_tienda":
        return payload

    raw_sid = user.get("store_id")
    store_id: Optional[int] = int(raw_sid) if raw_sid is not None else None
    store_code = user.get("store_code")
    store_name = user.get("store_name")
    store_city_low = (user.get("store_city") or "").strip().lower() or None

    sc_low = store_code.lower() if store_code else None
    sn_low = store_name.lower() if store_name else None
    tokens_set = {"cedis"}
    if store_id is not None:
        tokens_set.add(str(store_id))
    if sc_low:
        tokens_set.add(sc_low)
    if sn_low:
        tokens_set.add(sn_low)
    allowed_tokens = frozenset(tokens_set)

    is_forbidden = _is_forbidden_key
    sanitize_text = _sanitize_text_for_store_manager
    store_matches = _store_matches_fast
    per_store_dicts = PER_STORE_DICT_KEYS
    per_store_lists = PER_STORE_LIST_KEYS
    text_keys = TEXT_SANITIZE_KEYS

    def _clean(obj: Any, parent_key: Optional[str] = None) -> Any:
        t = type(obj)
        if t is dict:
            if parent_key in per_store_dicts and store_id is not None:
                filtered_dict: Dict[str, Any] = {}
                for k, v in obj.items():
                    ks = k if type(k) is str else str(k)
                    if is_forbidden(ks):
                        continue
                    if store_matches(ks, store_id, sc_low, sn_low, allowed_tokens):
                        filtered_dict[k] = _clean(v, None)
                return filtered_dict

            out: Dict[str, Any] = {}
            for k, v in obj.items():
                ks = k if type(k) is str else str(k)
                if is_forbidden(ks):
                    continue
                k_low = ks.lower()
                tv = type(v)
                if tv is str:
                    out[k] = sanitize_text(v, store_name) if k_low in text_keys else v
                elif tv is dict or tv is list:
                    out[k] = _clean(v, k_low)
                else:
                    out[k] = v
            return out

        if t is list:
            if not obj:
                return []
            if parent_key == "columns":
                res = []
                for item in obj:
                    if type(item) is dict:
                        if is_forbidden(str(item.get("key") or "")) or is_forbidden(str(item.get("label") or "")):
                            continue
                    res.append(_clean(item, None))
                return res

            if parent_key == "adjustments":
                res = []
                for item in obj:
                    if type(item) is dict:
                        aname = str(item.get("name") or "").lower()
                        adetail = str(item.get("detail") or "").lower()
                        if any(w in aname or w in adetail for w in ("presupuesto", "budget", "costo", "margen")):
                            continue
                    res.append(_clean(item, None))
                return res

            if parent_key == "cities" and store_city_low:
                return [
                    item
                    for item in obj
                    if type(item) is not str or item.strip().lower() in (store_city_low, "todas")
                ]

            if parent_key in ("missing_fields", "uncertified_fields"):
                return [
                    item
                    for item in obj
                    if type(item) is not str or not is_forbidden(item)
                ]

            if parent_key in per_store_lists and store_id is not None:
                res = []
                for item in obj:
                    ti = type(item)
                    if ti is dict:
                        loc_type = item.get("location_type")
                        if loc_type == "cedis":
                            res.append(_clean(item, None))
                            continue
                        loc_code = item.get("location_code")
                        if loc_code and str(loc_code).strip().lower() == "cedis":
                            res.append(_clean(item, None))
                            continue
                        item_sid = item.get("store_id")
                        if item_sid is not None:
                            if int(item_sid) != store_id:
                                continue
                        elif not store_matches(item, store_id, sc_low, sn_low, allowed_tokens):
                            continue
                        res.append(_clean(item, None))
                    elif ti is str:
                        if store_matches(item, store_id, sc_low, sn_low, allowed_tokens):
                            res.append(item)
                    else:
                        res.append(_clean(item, None))
                return res

            return [
                _clean(item, None) if (type(item) is dict or type(item) is list) else item
                for item in obj
            ]

        return obj

    return _clean(payload, None)
