"""Seguridad, control de acceso estricto (RBAC), verificación de contraseña personal,
suplentes con vigencia, sanitización por rol y bitácora inalterable.

Cumple estrictamente la Decisión D3 y Prompt Maestro Sec. 5.
"""

from __future__ import annotations

import functools
import json
import re
import sqlite3
import threading
import time
import uuid
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Set, Tuple

from werkzeug.security import check_password_hash, generate_password_hash

from db import (
    DEFAULT_ROLE_PERMISSIONS_SEED,
    ensure_default_role_permissions,
    now_iso,
    today_iso,
)

# Propietario técnico exclusivo del sistema (Kevin Reyna — cubre los 3 correos autorizados)
SYSTEM_OWNER_EMAILS: FrozenSet[str] = frozenset(
    {
        "kevin.reyna@creatamuebles.com",
        "kevin.reyna@grupoanipa.com",
        "kevin.reyna@grupoanipaa.com",
    }
)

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


class RateLimitExceededError(SecurityError):
    status_code = 429

    def __init__(
        self,
        message: str = "Demasiados intentos fallidos. Espera unos minutos antes de volver a intentar.",
    ):
        super().__init__(message, status_code=429, code="rate_limit_exceeded")


# ---------------------------------------------------------------------------
# Rate limiting en memoria thread-safe (por IP + usuario)
# ---------------------------------------------------------------------------

AUTH_RATE_LIMIT_MAX_FAILURES = 10
AUTH_RATE_LIMIT_WINDOW_SECONDS = 300.0
_AUTH_RATE_LIMIT_MAX_KEYS = 4096


class _InMemoryAuthRateLimiter:
    """Limita intentos fallidos por `(scope, ip, usuario)` usando ventana deslizante thread-safe."""

    def __init__(
        self,
        max_failures: int = AUTH_RATE_LIMIT_MAX_FAILURES,
        window_seconds: float = AUTH_RATE_LIMIT_WINDOW_SECONDS,
    ) -> None:
        self._max_failures = max_failures
        self._window = window_seconds
        self._lock = threading.Lock()
        self._failures: Dict[Tuple[str, str, str], List[float]] = {}

    def _make_key(self, scope: str, ip: str, identifier: str) -> Tuple[str, str, str]:
        return (
            (scope or "auth").strip().lower(),
            (ip or "unknown").strip(),
            (identifier or "").strip().lower(),
        )

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self._window
        stale = []
        for k, timestamps in self._failures.items():
            kept = [t for t in timestamps if t > cutoff]
            if kept:
                self._failures[k] = kept
            else:
                stale.append(k)
        for k in stale:
            self._failures.pop(k, None)

    def check(self, scope: str, ip: str, identifier: str) -> None:
        key = self._make_key(scope, ip, identifier)
        now = time.monotonic()
        with self._lock:
            cutoff = now - self._window
            kept = [t for t in self._failures.get(key, ()) if t > cutoff]
            if kept:
                self._failures[key] = kept
            else:
                self._failures.pop(key, None)
            if len(kept) >= self._max_failures:
                raise RateLimitExceededError(
                    "Demasiados intentos fallidos. Espera 5 minutos antes de volver a intentar."
                )

    def record_failure(self, scope: str, ip: str, identifier: str) -> int:
        key = self._make_key(scope, ip, identifier)
        now = time.monotonic()
        with self._lock:
            if len(self._failures) >= _AUTH_RATE_LIMIT_MAX_KEYS:
                self._prune_locked(now)
            cutoff = now - self._window
            kept = [t for t in self._failures.get(key, ()) if t > cutoff]
            kept.append(now)
            self._failures[key] = kept
            return len(kept)

    def reset(self, scope: str, ip: str, identifier: str) -> None:
        key = self._make_key(scope, ip, identifier)
        with self._lock:
            self._failures.pop(key, None)

    def clear_all(self) -> None:
        with self._lock:
            self._failures.clear()


_AUTH_RATE_LIMITER = _InMemoryAuthRateLimiter()


def _get_client_ip_for_rate_limit(explicit_ip: Optional[str] = None) -> str:
    if explicit_ip:
        return str(explicit_ip).strip()
    try:
        from flask import has_request_context, request

        if has_request_context():
            return (request.remote_addr or "unknown").strip()
    except Exception:
        pass
    return "local"


def check_auth_rate_limit(scope: str, identifier: str, *, ip: Optional[str] = None) -> None:
    """Lanza `RateLimitExceededError` (429) si `(scope, ip, identifier)` alcanzó el límite de fallos."""
    _AUTH_RATE_LIMITER.check(scope, _get_client_ip_for_rate_limit(ip), identifier)


def record_auth_failure(scope: str, identifier: str, *, ip: Optional[str] = None) -> int:
    """Registra un intento fallido de autenticación o contraseña protegida."""
    return _AUTH_RATE_LIMITER.record_failure(scope, _get_client_ip_for_rate_limit(ip), identifier)


def reset_auth_rate_limit(scope: str, identifier: str, *, ip: Optional[str] = None) -> None:
    """Limpia el contador de fallos tras una verificación exitosa."""
    _AUTH_RATE_LIMITER.reset(scope, _get_client_ip_for_rate_limit(ip), identifier)


def clear_auth_rate_limits() -> None:
    """Limpia todos los contadores en memoria (útil en pruebas)."""
    _AUTH_RATE_LIMITER.clear_all()


def _resolve_optional_conn(conn: Optional[sqlite3.Connection]) -> Optional[sqlite3.Connection]:
    """Obtiene la conexión SQLite del request Flask activo si el caller no pasó `conn`."""
    if conn is not None:
        return conn
    try:
        from flask import g, has_request_context

        if has_request_context():
            g_conn = getattr(g, "_panel_db_conn", None)
            if g_conn is not None:
                return g_conn
    except Exception:
        pass
    return None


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
    # Gerente comercial y Dirección (descuentos); exhibición, estatus, formato, ciudad, Top manual, sustituye a, picos
    "manual_discount_pct": {
        "level": "normal",
        "roles": {"gerente_comercial", "direccion"},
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
    # Pedidos de compra (10.1 + Complemento Sesión de Compra)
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
    "proposal_return": {
        "protected": True,
        "roles": {"direccion"},
        "delegable_from": "direccion",
    },
    "proposal_merge_po": {
        "protected": True,
        "roles": {"direccion"},
        "delegable_from": "direccion",
    },
    "purchase_session_manage": {
        "protected": False,
        "roles": {"compras", "direccion"},
        "delegable_from": None,
    },
    "purchase_budget_override": {
        "protected": True,
        "roles": {"direccion"},
        "delegable_from": "direccion",
    },
    "import_basket_close": {
        "protected": True,
        "roles": {"compras", "direccion"},
        "delegable_from": "direccion",
    },
    "po_confirm": {
        "protected": True,
        "roles": {"compras", "direccion"},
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
        "roles": {"gerente_comercial", "direccion"},
        "delegable_from": "gerente_comercial",
    },
    "discount_batch_apply": {
        "protected": True,
        "roles": {"gerente_comercial", "direccion"},
        "delegable_from": "gerente_comercial",
    },
    "discount_batch_cancel": {
        "protected": True,
        "roles": {"gerente_comercial", "direccion"},
        "delegable_from": "gerente_comercial",
    },
    "rezagado_clock_control": {
        "protected": True,
        "roles": {"gerente_comercial"},
        "delegable_from": "gerente_comercial",
    },
    "discount_off_ladder": {
        "protected": True,
        "roles": {"gerente_comercial", "direccion"},
        "delegable_from": "gerente_comercial",
    },
    "discount_margin_cut": {
        "protected": True,
        "roles": {"direccion"},
        "delegable_from": "direccion",
    },
    # Análisis de inventario (Complemento 15 dic / Complemento 2 — 8.º espacio local, sin Odoo)
    "inventory_analysis_approve": {
        "protected": True,
        "roles": {"direccion"},
        "delegable_from": "direccion",
    },
    "inventory_analysis_convert": {
        "protected": False,
        "roles": {"gerente_comercial", "direccion"},
        "delegable_from": "gerente_comercial",
    },
    "inventory_analysis_po_action": {
        "protected": False,
        "roles": {"compras", "direccion"},
        "delegable_from": "direccion",
    },
    "inventory_analysis_po_bet": {
        "protected": True,
        "roles": {"direccion"},
        "delegable_from": "direccion",
    },
    "inventory_analysis_rotation_cut": {
        "protected": True,
        "roles": {"direccion"},
        "delegable_from": "direccion",
    },
    "inventory_analysis_store_accept": {
        "protected": False,
        "roles": {"gerente_tienda", "gerente_comercial", "direccion"},
        "delegable_from": None,
    },
    "inventory_analysis_inspect_store": {
        "protected": False,
        "roles": {"gerente_tienda", "gerente_comercial", "direccion"},
        "delegable_from": None,
    },
    "inventory_analysis_inspect_cedis": {
        "protected": False,
        "roles": {"almacen", "direccion"},
        "delegable_from": None,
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
        "roles": {"direccion"},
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
    "analisis_inventario": {"direccion", "compras", "gerente_comercial", "gerente_tienda", "almacen", "administrador"},
    "configuracion": {"direccion", "compras", "gerente_comercial", "almacen", "administrador"},
}


# ---------------------------------------------------------------------------
# Exclusividad técnica (Kevin) y caché de `role_permissions` + overrides por usuario
# ---------------------------------------------------------------------------

_ROLE_PERMS_LOCK = threading.RLock()
_ROLE_PERMS_CACHE: Dict[str, Dict[str, Dict[str, Any]]] = {}


def _conn_db_key(conn: Optional[sqlite3.Connection]) -> str:
    if conn is None:
        return ""
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
        return str(row[2] or ":memory:") if row else ":memory:"
    except Exception:
        return ":memory:"


def invalidate_role_permissions_cache(db_path: Optional[str] = None) -> None:
    """Invalida la caché en memoria de `role_permissions`."""
    with _ROLE_PERMS_LOCK:
        if db_path is None:
            _ROLE_PERMS_CACHE.clear()
        else:
            _ROLE_PERMS_CACHE.pop(str(db_path), None)
            # También limpiar por coincidencia normalizada en Windows
            norm_target = str(db_path).lower()
            for k in [key for key in _ROLE_PERMS_CACHE if key.lower() == norm_target]:
                _ROLE_PERMS_CACHE.pop(k, None)


def _user_identity_emails(user: Optional[Dict[str, Any]]) -> Set[str]:
    if not user:
        return set()
    emails: Set[str] = set()
    for field in ("username", "email", "alt_email"):
        val = (user.get(field) or "").strip().lower()
        if val:
            emails.add(val)
    return emails


def is_system_owner(user: Optional[Dict[str, Any]]) -> bool:
    """True únicamente si la cuenta activa corresponde al propietario técnico (Kevin Reyna)."""
    if not user or not user.get("active", 1):
        return False
    return bool(_user_identity_emails(user) & SYSTEM_OWNER_EMAILS)


def can_manage_accounts(user: Optional[Dict[str, Any]]) -> bool:
    """True SOLO si es propietario técnico (Kevin) o tiene rol `direccion` (falso para otros `administrador`)."""
    if not user or not user.get("active", 1):
        return False
    return is_system_owner(user) or user.get("role") == "direccion"


def check_system_owner(user: Optional[Dict[str, Any]]) -> None:
    """Exige que el usuario autenticado sea el propietario técnico del sistema (403 si no lo es)."""
    check_panel_access(user)
    if not is_system_owner(user):
        raise PermissionDeniedError(
            "Acceso denegado: esta sección técnica es exclusiva del propietario del sistema."
        )


def check_accounts_admin(user: Optional[Dict[str, Any]]) -> None:
    """Exige ser propietario técnico o Dirección para gestionar cuentas, roles y permisos (403 si no)."""
    check_panel_access(user)
    if not can_manage_accounts(user):
        raise PermissionDeniedError(
            "Acceso denegado: solo Dirección o el propietario técnico pueden administrar cuentas, roles y permisos."
        )


def _normalize_role_perm_entry(
    role: str,
    spaces: Iterable[str],
    capabilities: Dict[str, Any],
    updated_by: str = "sistema",
    updated_at: str = "",
) -> Dict[str, Any]:
    valid_spaces = sorted({s for s in spaces if s in SPACE_ACCESS})
    caps_in = capabilities if isinstance(capabilities, dict) else {}
    raw_fields = caps_in.get("fields", [])
    raw_actions = caps_in.get("actions", [])
    valid_fields = sorted({f for f in raw_fields if f in FIELD_PERMISSIONS and f not in LOCKED_FIELDS})
    valid_actions = sorted({a for a in raw_actions if a in ACTION_PERMISSIONS})
    # `admin_manage_users` nunca se asigna a roles fuera de `direccion` (Kevin lo obtiene vía `is_system_owner`)
    if role != "direccion" and "admin_manage_users" in valid_actions:
        valid_actions.remove("admin_manage_users")

    default_caps = DEFAULT_ROLE_PERMISSIONS_SEED.get(role, {}).get("capabilities", {})
    can_access = bool(caps_in.get("can_access_panel", default_caps.get("can_access_panel", role != "asesor_ventas")))
    hide_fin = True if role == "gerente_tienda" else bool(caps_in.get("hide_financials", default_caps.get("hide_financials", False)))
    own_store = True if role == "gerente_tienda" else bool(caps_in.get("own_store_only", default_caps.get("own_store_only", False)))

    return {
        "role": role,
        "role_label": ROLE_LABELS.get(role, role),
        "spaces": valid_spaces,
        "capabilities": {
            "fields": valid_fields,
            "actions": valid_actions,
            "can_access_panel": can_access,
            "hide_financials": hide_fin,
            "own_store_only": own_store,
        },
        "updated_by": updated_by or "sistema",
        "updated_at": updated_at or "",
    }


def _default_role_permissions_map() -> Dict[str, Dict[str, Any]]:
    return {
        role: _normalize_role_perm_entry(
            role,
            spec["spaces"],
            spec["capabilities"],
            updated_by="sistema",
            updated_at="",
        )
        for role, spec in DEFAULT_ROLE_PERMISSIONS_SEED.items()
    }


def _load_role_permissions_map(conn: Optional[sqlite3.Connection]) -> Dict[str, Dict[str, Any]]:
    if conn is None:
        return _default_role_permissions_map()

    db_key = _conn_db_key(conn)
    if db_key and db_key != ":memory:":
        with _ROLE_PERMS_LOCK:
            cached = _ROLE_PERMS_CACHE.get(db_key)
            if cached is not None:
                return cached

    try:
        rows = conn.execute(
            "SELECT role, spaces_json, capabilities_json, updated_by, updated_at FROM role_permissions"
        ).fetchall()
    except sqlite3.OperationalError:
        return _default_role_permissions_map()

    if len(rows) < len(ROLES):
        try:
            ensure_default_role_permissions(conn)
            rows = conn.execute(
                "SELECT role, spaces_json, capabilities_json, updated_by, updated_at FROM role_permissions"
            ).fetchall()
        except sqlite3.Error:
            pass

    result = _default_role_permissions_map()
    for r in rows:
        role = r["role"]
        if role not in ROLES:
            continue
        try:
            spaces = json.loads(r["spaces_json"] or "[]")
            if not isinstance(spaces, list):
                spaces = []
        except Exception:
            spaces = list(DEFAULT_ROLE_PERMISSIONS_SEED[role]["spaces"])
        try:
            caps = json.loads(r["capabilities_json"] or "{}")
            if not isinstance(caps, dict):
                caps = {}
        except Exception:
            caps = dict(DEFAULT_ROLE_PERMISSIONS_SEED[role]["capabilities"])
        result[role] = _normalize_role_perm_entry(
            role,
            spaces,
            caps,
            updated_by=r["updated_by"] or "sistema",
            updated_at=r["updated_at"] or "",
        )

    if db_key and db_key != ":memory:":
        with _ROLE_PERMS_LOCK:
            _ROLE_PERMS_CACHE[db_key] = result
    return result


def get_all_role_permissions(conn: sqlite3.Connection) -> Dict[str, Dict[str, Any]]:
    """Devuelve la configuración completa de permisos para los 7 roles desde `role_permissions`."""
    loaded = _load_role_permissions_map(conn)
    return {
        role: {
            "role": loaded[role]["role"],
            "role_label": loaded[role]["role_label"],
            "spaces": list(loaded[role]["spaces"]),
            "capabilities": {
                "fields": list(loaded[role]["capabilities"]["fields"]),
                "actions": list(loaded[role]["capabilities"]["actions"]),
                "can_access_panel": bool(loaded[role]["capabilities"]["can_access_panel"]),
                "hide_financials": bool(loaded[role]["capabilities"]["hide_financials"]),
                "own_store_only": bool(loaded[role]["capabilities"]["own_store_only"]),
            },
            "updated_by": loaded[role]["updated_by"],
            "updated_at": loaded[role]["updated_at"],
        }
        for role in ROLES
        if role in loaded
    }


def update_role_permissions(
    conn: sqlite3.Connection,
    role: str,
    spaces: List[str],
    capabilities: Dict[str, Any],
    updated_by: str,
    *,
    acting_user: Optional[Dict[str, Any]] = None,
    reason: str = "Actualización de permisos de rol",
) -> Dict[str, Any]:
    """Actualiza permisos de un rol en `role_permissions`, invalida caché y registra en `audit_log`."""
    if role not in ROLES:
        raise ValidationSecurityError(f"Rol no válido: {role}")
    if not isinstance(spaces, (list, tuple, set)):
        raise ValidationSecurityError("`spaces` debe ser una lista de espacios válidos.")
    if not isinstance(capabilities, dict):
        raise ValidationSecurityError("`capabilities` debe ser un diccionario.")

    prev_map = get_all_role_permissions(conn)
    old_entry = prev_map.get(role)

    now = now_iso()
    cleaned = _normalize_role_perm_entry(
        role,
        spaces,
        capabilities,
        updated_by=updated_by or "sistema",
        updated_at=now,
    )
    conn.execute(
        """
        INSERT INTO role_permissions (role, spaces_json, capabilities_json, updated_by, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(role) DO UPDATE SET
            spaces_json = excluded.spaces_json,
            capabilities_json = excluded.capabilities_json,
            updated_by = excluded.updated_by,
            updated_at = excluded.updated_at
        """,
        (
            role,
            json.dumps(cleaned["spaces"], ensure_ascii=False),
            json.dumps(cleaned["capabilities"], ensure_ascii=False),
            cleaned["updated_by"],
            now,
        ),
    )

    audit_actor = acting_user or {"id": None, "username": cleaned["updated_by"], "role": "sistema"}
    record_audit(
        conn,
        user=audit_actor,
        entity_type="role_permissions",
        field_name=role,
        old_value={"spaces": old_entry["spaces"], "capabilities": old_entry["capabilities"]} if old_entry else "",
        new_value={"spaces": cleaned["spaces"], "capabilities": cleaned["capabilities"]},
        reason=validate_reason(reason) if acting_user else (reason or "Actualización de permisos de rol"),
    )
    invalidate_role_permissions_cache(_conn_db_key(conn))
    return cleaned


def _parse_user_custom_permissions(user: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not user:
        return {}
    raw = user.get("custom_permissions_json")
    if isinstance(raw, dict):
        return raw
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _apply_set_override(
    base: Set[str],
    custom: Dict[str, Any],
    key: str,
    valid_universe: Iterable[str],
) -> Set[str]:
    universe = set(valid_universe)
    res = set(base) & universe
    direct = custom.get(key)
    if isinstance(direct, list):
        res = {str(x) for x in direct if str(x) in universe}
    elif isinstance(direct, dict):
        for k, flag in direct.items():
            if str(k) in universe:
                if flag:
                    res.add(str(k))
                else:
                    res.discard(str(k))
    add_list = custom.get(f"{key}_add")
    if isinstance(add_list, list):
        for x in add_list:
            if str(x) in universe:
                res.add(str(x))
    rem_list = custom.get(f"{key}_remove")
    if isinstance(rem_list, list):
        for x in rem_list:
            res.discard(str(x))
    return res


def _resolve_effective_user_permissions(
    user: Dict[str, Any],
    conn: Optional[sqlite3.Connection] = None,
) -> Dict[str, Any]:
    """Combina `role_permissions` del rol + overrides de `users.custom_permissions_json` respetando invariantes."""
    role = user.get("role", "")
    role_map = _load_role_permissions_map(conn)
    role_entry = role_map.get(role) or _default_role_permissions_map().get(role) or {
        "spaces": [],
        "capabilities": {"fields": [], "actions": [], "can_access_panel": False, "hide_financials": True, "own_store_only": True},
    }
    caps = role_entry.get("capabilities") or {}
    custom = _parse_user_custom_permissions(user)

    spaces = _apply_set_override(set(role_entry.get("spaces") or ()), custom, "spaces", SPACE_ACCESS.keys())
    fields = _apply_set_override(set(caps.get("fields") or ()), custom, "fields", FIELD_PERMISSIONS.keys())
    actions = _apply_set_override(set(caps.get("actions") or ()), custom, "actions", ACTION_PERMISSIONS.keys())

    # Invariante 1: campos de Odoo/ERP permanecen SIEMPRE bloqueados
    fields -= LOCKED_FIELDS

    # Invariante 2: `admin_manage_users` es exclusivo de Kevin (`is_system_owner`) o `direccion`
    if can_manage_accounts(user):
        actions.add("admin_manage_users")
    else:
        actions.discard("admin_manage_users")

    can_access = bool(caps.get("can_access_panel", role != "asesor_ventas"))
    if isinstance(custom.get("can_access_panel"), bool):
        can_access = custom["can_access_panel"]

    # Invariante 3: el propietario técnico siempre conserva acceso al panel y configuración técnica
    if is_system_owner(user):
        can_access = True
        spaces.add("configuracion")

    hide_fin = True if role == "gerente_tienda" else bool(caps.get("hide_financials", False))
    own_store = True if role == "gerente_tienda" else bool(caps.get("own_store_only", False))
    if role != "gerente_tienda":
        if isinstance(custom.get("hide_financials"), bool):
            hide_fin = custom["hide_financials"]
        if isinstance(custom.get("own_store_only"), bool):
            own_store = custom["own_store_only"]

    return {
        "spaces": spaces,
        "fields": fields,
        "actions": actions,
        "can_access_panel": can_access,
        "hide_financials": hide_fin,
        "own_store_only": own_store,
        "custom_overrides": custom,
    }


# ---------------------------------------------------------------------------
# Contraseñas (PBKDF2 vía werkzeug.security) y helpers de `session_version` (Fase 2)
# ---------------------------------------------------------------------------

def get_user_session_version(user: Optional[Dict[str, Any]]) -> Optional[int]:
    """Devuelve `users.session_version` si la columna existe; None (no-op) mientras no esté migrada."""
    if not user or "session_version" not in user or user.get("session_version") is None:
        return None
    try:
        return int(user["session_version"])
    except (TypeError, ValueError):
        return None


def is_session_version_valid(user: Optional[Dict[str, Any]], session_version: Any) -> bool:
    """Valida la versión de sesión contra `users.session_version` (no-op True si la columna no existe aún)."""
    current_ver = get_user_session_version(user)
    if current_ver is None:
        return True
    if session_version is None:
        return False
    try:
        return int(session_version) == current_ver
    except (TypeError, ValueError):
        return False


def _users_has_session_version_column(conn: sqlite3.Connection) -> bool:
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
        return "session_version" in cols
    except sqlite3.Error:
        return False


def bump_user_session_version(conn: sqlite3.Connection, user_id: int) -> Optional[int]:
    """Incrementa `users.session_version` si la columna existe (no-op seguro si aún no existe en BD)."""
    if not _users_has_session_version_column(conn):
        return None
    conn.execute(
        "UPDATE users SET session_version = COALESCE(session_version, 1) + 1 WHERE id = ?",
        (int(user_id),),
    )
    row = conn.execute(
        "SELECT session_version FROM users WHERE id = ?",
        (int(user_id),),
    ).fetchone()
    return int(row[0]) if row and row[0] is not None else None


def bump_role_session_version(conn: sqlite3.Connection, role: str) -> int:
    """Incrementa `users.session_version` para todos los usuarios de un rol si la columna existe."""
    if not _users_has_session_version_column(conn):
        return 0
    cur = conn.execute(
        "UPDATE users SET session_version = COALESCE(session_version, 1) + 1 WHERE role = ?",
        (role,),
    )
    return int(cur.rowcount or 0)


def hash_password(plain_password: str) -> str:
    return generate_password_hash(plain_password, method="pbkdf2:sha256", salt_length=16)


def verify_personal_password(
    user: Dict[str, Any],
    plain_password: Optional[str],
    *,
    enforce_rate_limit: bool = True,
) -> bool:
    if not user:
        return False
    identifier = str(user.get("username") or user.get("id") or "").strip().lower()
    if enforce_rate_limit and identifier:
        check_auth_rate_limit("protected_password", identifier)

    stored_hash = user.get("password_hash") or ""
    ok = bool(plain_password) and bool(stored_hash) and check_password_hash(stored_hash, str(plain_password))
    if enforce_rate_limit and identifier:
        if ok:
            reset_auth_rate_limit("protected_password", identifier)
        else:
            record_auth_failure("protected_password", identifier)
    return ok


def change_user_password(
    conn: sqlite3.Connection,
    user: Dict[str, Any],
    current_password: Optional[str],
    new_password: Optional[str],
) -> Dict[str, Any]:
    """Cambia la contraseña personal validando la actual, exigiendo ≥6 caracteres y distinta a la actual.

    Limpia `must_change_password = 0` y registra el evento en `audit_log` SIN texto plano de contraseñas.
    """
    if not user or not user.get("id"):
        raise AuthenticationFailedError("Sesión no iniciada.")
    if not user.get("active", 1):
        raise PermissionDeniedError("Usuario desactivado.")
    if not verify_personal_password(user, current_password):
        raise AuthenticationFailedError("La contraseña actual es incorrecta.")

    new_pwd = str(new_password or "")
    cur_pwd = str(current_password or "")
    if len(new_pwd) < 6:
        raise ValidationSecurityError("La nueva contraseña debe tener al menos 6 caracteres.")
    if new_pwd == cur_pwd:
        raise ValidationSecurityError("La nueva contraseña debe ser diferente a la contraseña actual.")

    new_hash = hash_password(new_pwd)
    conn.execute(
        "UPDATE users SET password_hash = ?, must_change_password = 0 WHERE id = ?",
        (new_hash, int(user["id"])),
    )
    bump_user_session_version(conn, int(user["id"]))
    record_audit(
        conn,
        user=user,
        entity_type="user",
        entity_id=int(user["id"]),
        field_name="password_change",
        old_value="[redacted]",
        new_value="updated;must_change_password=0",
        reason="Cambio de contraseña personal",
    )
    return {
        "ok": True,
        "user_id": int(user["id"]),
        "username": user["username"],
        "must_change_password": False,
    }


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
           OR (u.email IS NOT NULL AND u.email <> '' AND LOWER(u.email) = ?)
           OR (u.alt_email IS NOT NULL AND u.alt_email <> '' AND LOWER(u.alt_email) = ?)
        ORDER BY u.active DESC, u.id ASC
        LIMIT 1
        """,
        (cleaned, cleaned, cleaned),
    ).fetchone()
    if row:
        return dict(row)

    # Alias garantizados para el propietario técnico (Kevin Reyna: @creatamuebles.com, @grupoanipa.com, @grupoanipaa.com)
    if cleaned in SYSTEM_OWNER_EMAILS:
        owner_list = sorted(SYSTEM_OWNER_EMAILS)
        ph = ",".join("?" for _ in owner_list)
        owner_row = conn.execute(
            f"""
            SELECT u.*, s.code AS store_code, s.name AS store_name, s.format AS store_format, s.city AS store_city
            FROM users u
            LEFT JOIN stores s ON s.id = u.store_id
            WHERE LOWER(u.username) IN ({ph})
               OR LOWER(COALESCE(u.email, '')) IN ({ph})
               OR LOWER(COALESCE(u.alt_email, '')) IN ({ph})
            ORDER BY u.active DESC, u.id ASC
            LIMIT 1
            """,
            tuple(owner_list) * 3,
        ).fetchone()
        if owner_row:
            return dict(owner_row)
    return None


def public_user_view(
    user: Dict[str, Any],
    active_delegations: Optional[List[Dict[str, Any]]] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> Dict[str, Any]:
    """Devuelve representación pública del usuario sin `password_hash`."""
    role = user["role"]
    eff = _resolve_effective_user_permissions(user, conn=conn)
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
        "must_change_password": bool(user.get("must_change_password", 0)),
        "is_system_owner": is_system_owner(user),
        "can_manage_accounts": can_manage_accounts(user),
        "allowed_spaces": sorted(eff["spaces"]),
        "custom_permissions": eff["custom_overrides"],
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


# ---------------------------------------------------------------------------
# Verificaciones estrictas de acceso
# ---------------------------------------------------------------------------

def check_panel_access(user: Optional[Dict[str, Any]], conn: Optional[sqlite3.Connection] = None) -> None:
    """Bloquea a usuarios inactivos o sin permiso de acceso al panel (por defecto `asesor_ventas`, 403)."""
    if not user:
        raise AuthenticationFailedError("Sesión no iniciada.")
    if not user.get("active", 1):
        raise PermissionDeniedError("Usuario desactivado.")
    eff = _resolve_effective_user_permissions(user, conn=conn)
    if not eff["can_access_panel"]:
        raise PermissionDeniedError(
            "Acceso denegado: el rol Asesor de ventas no tiene acceso al Panel Maestro."
        )


def check_space_access(user: Dict[str, Any], space: str, conn: Optional[sqlite3.Connection] = None) -> None:
    """Valida que el rol (y overrides del usuario) tenga acceso al espacio solicitado."""
    check_panel_access(user, conn=conn)
    eff = _resolve_effective_user_permissions(user, conn=conn)
    if space not in eff["spaces"]:
        raise PermissionDeniedError(
            f"Tu rol ({ROLE_LABELS.get(user['role'], user['role'])}) no tiene acceso a {space}."
        )


def check_store_scope(
    user: Dict[str, Any],
    target_store_id: int,
    conn: Optional[sqlite3.Connection] = None,
) -> None:
    """Si el usuario es `gerente_tienda` o su rol tiene `own_store_only`, exige operar sobre su propia tienda."""
    resolved_conn = _resolve_optional_conn(conn)
    check_panel_access(user, conn=resolved_conn)
    eff = _resolve_effective_user_permissions(user, conn=resolved_conn)
    if user.get("role") == "gerente_tienda" or eff.get("own_store_only"):
        if not user.get("store_id") or int(user["store_id"]) != int(target_store_id):
            raise PermissionDeniedError(
                "Solo puedes consultar y operar sobre tu propia tienda."
            )


def _resolve_field_or_action_delegation(
    conn: sqlite3.Connection,
    user: Dict[str, Any],
    kind: str,
    perm_name: str,
    delegable_from: Optional[str],
    *,
    as_of_date: Optional[str] = None,
    active_delegations: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[bool, Optional[str]]:
    if not delegable_from:
        return False, None
    role_map = _load_role_permissions_map(conn)
    delegator_caps = (role_map.get(delegable_from) or {}).get("capabilities") or {}
    delegator_set = set(delegator_caps.get(kind) or ())
    if perm_name not in delegator_set:
        return False, None
    delegations = (
        active_delegations
        if active_delegations is not None
        else get_active_delegations(conn, user["id"], as_of_date=as_of_date)
    )
    for d in delegations:
        if d["scope_role"] == delegable_from:
            return True, d["delegator_username"]
    return False, None


def get_field_access_for_user(
    conn: sqlite3.Connection,
    user: Dict[str, Any],
    field_name: str,
    *,
    active_delegations: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Indica si una celda es bloqueada, editable normal, protegida o solo lectura para este usuario."""
    check_panel_access(user, conn=conn)
    eff = _resolve_effective_user_permissions(user, conn=conn)
    is_visible = not (eff.get("hide_financials") and _is_forbidden_financial_key(field_name))
    if field_name in LOCKED_FIELDS:
        return {"editable": False, "level": "bloqueada", "requires_password": False, "visible": is_visible}
    spec = FIELD_PERMISSIONS.get(field_name)
    if not spec:
        return {"editable": False, "level": "solo_lectura", "requires_password": False, "visible": is_visible}

    if field_name in eff["fields"]:
        ok, on_behalf = True, None
    else:
        ok, on_behalf = _resolve_field_or_action_delegation(
            conn,
            user,
            "fields",
            field_name,
            spec.get("delegable_from"),
            active_delegations=active_delegations,
        )
    if not ok or not is_visible:
        return {"editable": False, "level": "solo_lectura", "requires_password": False, "visible": is_visible}
    level = spec["level"]
    return {
        "editable": True,
        "level": level,
        "requires_password": level == "protegida",
        "on_behalf_of": on_behalf,
        "visible": True,
    }


def get_role_capabilities_matrix(conn: sqlite3.Connection, user: Dict[str, Any]) -> Dict[str, Any]:
    """Devuelve al frontend la matriz exacta de campos editables/protegidos y acciones permitidas.

    Lee `role_permissions` + `users.custom_permissions_json` y precarga `approval_delegates` una sola vez.
    """
    check_panel_access(user, conn=conn)
    eff = _resolve_effective_user_permissions(user, conn=conn)
    delegations = get_active_delegations(conn, user["id"])
    fields: Dict[str, Dict[str, Any]] = {}
    for fname in LOCKED_FIELDS:
        fields[fname] = {"editable": False, "level": "bloqueada", "requires_password": False}
    for fname, spec in FIELD_PERMISSIONS.items():
        if fname in eff["fields"]:
            ok, on_behalf = True, None
        else:
            ok, on_behalf = _resolve_field_or_action_delegation(
                conn,
                user,
                "fields",
                fname,
                spec.get("delegable_from"),
                active_delegations=delegations,
            )
        if ok:
            lvl = spec["level"]
            fields[fname] = {
                "editable": True,
                "level": lvl,
                "requires_password": lvl == "protegida",
                "on_behalf_of": on_behalf,
            }
        else:
            fields[fname] = {"editable": False, "level": "solo_lectura", "requires_password": False}

    actions: Dict[str, Dict[str, Any]] = {}
    for aname, spec in ACTION_PERMISSIONS.items():
        if aname == "admin_manage_users":
            ok, on_behalf = can_manage_accounts(user), None
        elif aname in eff["actions"]:
            ok, on_behalf = True, None
        else:
            ok, on_behalf = _resolve_field_or_action_delegation(
                conn,
                user,
                "actions",
                aname,
                spec.get("delegable_from"),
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
        "is_system_owner": is_system_owner(user),
        "can_manage_accounts": can_manage_accounts(user),
        "technical_access": is_system_owner(user),
        "must_change_password": bool(user.get("must_change_password", 0)),
        "spaces": sorted(eff["spaces"]),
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
    check_panel_access(user, conn=conn)
    if field_name in LOCKED_FIELDS:
        raise PermissionDeniedError(
            f"El campo '{field_name}' proviene de Odoo y está bloqueado en el panel."
        )
    spec = FIELD_PERMISSIONS.get(field_name)
    if not spec:
        raise PermissionDeniedError(f"El campo '{field_name}' no es editable desde el panel.")

    eff = _resolve_effective_user_permissions(user, conn=conn)
    if field_name in eff["fields"]:
        ok, on_behalf_of = True, None
    else:
        ok, on_behalf_of = _resolve_field_or_action_delegation(
            conn,
            user,
            "fields",
            field_name,
            spec.get("delegable_from"),
            as_of_date=as_of_date,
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
    check_panel_access(user, conn=conn)
    spec = ACTION_PERMISSIONS.get(action_name)
    if not spec:
        raise PermissionDeniedError(f"Acción no reconocida o no permitida: {action_name}")

    if action_name == "admin_manage_users":
        ok, on_behalf_of = can_manage_accounts(user), None
    else:
        eff = _resolve_effective_user_permissions(user, conn=conn)
        if action_name in eff["actions"]:
            ok, on_behalf_of = True, None
        else:
            ok, on_behalf_of = _resolve_field_or_action_delegation(
                conn,
                user,
                "actions",
                action_name,
                spec.get("delegable_from"),
                as_of_date=as_of_date,
            )
    if not ok:
        raise PermissionDeniedError(
            f"Tu rol ({ROLE_LABELS.get(user['role'], user['role'])}) no tiene permiso para '{action_name}'."
        )

    if target_store_id is not None:
        check_store_scope(user, target_store_id, conn=conn)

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


def has_action_permission(
    conn: sqlite3.Connection,
    user: Dict[str, Any],
    action_name: str,
    *,
    as_of_date: Optional[str] = None,
) -> bool:
    """Comprueba si un usuario tiene permiso efectivo (o delegación vigente) para una acción."""
    spec = ACTION_PERMISSIONS.get(action_name)
    if not spec:
        return False
    if action_name == "admin_manage_users":
        return can_manage_accounts(user)
    eff = _resolve_effective_user_permissions(user, conn=conn)
    if action_name in eff["actions"]:
        return True
    ok, _ = _resolve_field_or_action_delegation(
        conn,
        user,
        "actions",
        action_name,
        spec.get("delegable_from"),
        as_of_date=as_of_date,
    )
    return bool(ok)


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
    "freight_amount",
    "subtotal_no_iva",
    "subtotal_with_iva",
    "total_landed",
    "immediate_outflow",
    "deferred_outflow",
    "remaining_balance",
    "session_bought_landed",
    "payment_terms_label",
    "cashflow",
    "close_summary_json",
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
    # Paso 2 (Complemento 11 dic): dinero detenido, costos/márgenes reales y ventas bajo costo
    "unexhibited_money_stopped",
    "money_stopped",
    "store_bodega_unexhibited_money_stopped",
    "unexhibited_60d_cost_mxn",
    "unexhibited_60d_cost",
    "real_margin_after_discount_pct",
    "real_margin_landed_pct",
    "margin_landed_pct",
    "next_margin_pct",
    "below_cost_loss_mxn_12m",
    "below_cost_units_12m",
    "below_cost_lines_12m",
    "below_cost_sales",
    "line_total_cost",
    "merchandise_cost",
    "order_cost_supplier",
    "order_cost_freight",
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
    "money_stopped",
    "dinero detenido",
    "dinero_detenido",
    "below_cost",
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
    "store_bodega_unexhibited_days",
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
        "eligible_display_stores",
        "eligible_stores",
        "floor_display_events",
        "store_bodega_unexhibited",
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


_STORE_ONLY_FORBIDDEN_KEYS: FrozenSet[str] = frozenset({"best_store_name"})


@functools.lru_cache(maxsize=2048)
def _is_forbidden_key(key: str) -> bool:
    k_low = key.lower()
    if k_low in FORBIDDEN_KEYS_GERENTE_TIENDA:
        return True
    for tok in FORBIDDEN_KEY_SUBSTRINGS:
        if tok in k_low:
            return True
    return False


@functools.lru_cache(maxsize=2048)
def _is_forbidden_financial_key(key: str) -> bool:
    k_low = key.lower()
    if k_low in _STORE_ONLY_FORBIDDEN_KEYS:
        return False
    return _is_forbidden_key(k_low)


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


def _sanitize_text_for_user(
    text: str,
    own_store_name: Optional[str],
    *,
    hide_financials: bool = True,
    own_store_only: bool = True,
) -> str:
    """Elimina cláusulas de margen/costo/presupuesto y/o menciones a otras tiendas según capacidades."""
    if not text or not _FAST_TEXT_TRIGGER_RE.search(text):
        return text

    out = text
    if hide_financials:
        out = _PAREN_FIN_CLAUSE_RE.sub("", out)
        out = _FIN_MARGIN_OUTSIDE_RE.sub("", out)
        out = _SOBRE_COSTO_RE.sub("", out)
        out = _COSTO_PREFIX_RE.sub("", out)
        out = _COSTO_SUFFIX_RE.sub("", out)
        out = _COSTO_WORD_RE.sub("dato maestro", out)

    if own_store_only:
        for sales_re, name_re in _get_store_text_patterns(own_store_name or ""):
            out = sales_re.sub("; con rotación activa en otra sucursal", out)
            out = name_re.sub("otra sucursal", out)

    out = _SPACE_PUNCT_RE.sub(r"\1", out)
    out = _MULTI_SPACE_RE.sub(" ", out).strip()
    return out


def _store_matches_fast(
    key_or_item: Any,
    store_id: Optional[int],
    store_code_low: Optional[str],
    store_name_low: Optional[str],
    allowed_tokens: FrozenSet[str],
) -> bool:
    """True si la clave o dict pertenece a la tienda del usuario o a CEDIS."""
    if isinstance(key_or_item, dict):
        loc_type = key_or_item.get("location_type")
        if loc_type == "cedis":
            return True
        loc_code = key_or_item.get("location_code")
        if loc_code and str(loc_code).strip().lower() == "cedis":
            return True
        sid = key_or_item.get("store_id")
        if sid is not None:
            return store_id is not None and int(sid) == store_id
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


def sanitize_payload_for_user(
    payload: Any,
    user: Optional[Dict[str, Any]],
    *,
    allow_keys: Optional[Iterable[str]] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> Any:
    """Elimina en servidor costos/márgenes/presupuesto y/o otras tiendas según `gerente_tienda`
    o las capacidades `hide_financials` y `own_store_only` configuradas en `role_permissions`.

    Cuando el 8.º espacio (`analisis_inventario`) pasa `allow_keys`, dichas claves exclusivas
    conservan la comparativa de venta entre tiendas (solo unidades y explicación de movimiento)
    manteniendo 100% bloqueadas las claves financieras (costos, márgenes, presupuesto).
    """
    if not user:
        return payload

    resolved_conn = _resolve_optional_conn(conn)
    eff = _resolve_effective_user_permissions(user, conn=resolved_conn)
    hide_fin = (user.get("role") == "gerente_tienda") or bool(eff.get("hide_financials"))
    own_store = (user.get("role") == "gerente_tienda") or bool(eff.get("own_store_only"))
    if not hide_fin and not own_store:
        return payload

    allow_keys_set: FrozenSet[str] = frozenset(str(k).lower() for k in (allow_keys or ()))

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

    is_fin_forbidden = _is_forbidden_financial_key
    store_only_forbidden = _STORE_ONLY_FORBIDDEN_KEYS
    sanitize_text = _sanitize_text_for_user
    store_matches = _store_matches_fast
    per_store_dicts = PER_STORE_DICT_KEYS
    per_store_lists = PER_STORE_LIST_KEYS
    text_keys = TEXT_SANITIZE_KEYS

    def _should_drop_key(ks: str) -> bool:
        if hide_fin and is_fin_forbidden(ks):
            return True
        if own_store and ks.lower() in store_only_forbidden:
            return True
        return False

    def _clean(obj: Any, parent_key: Optional[str] = None) -> Any:
        t = type(obj)
        if t is dict:
            if own_store and parent_key in per_store_dicts:
                filtered_dict: Dict[str, Any] = {}
                for k, v in obj.items():
                    ks = k if type(k) is str else str(k)
                    if _should_drop_key(ks):
                        continue
                    if store_matches(ks, store_id, sc_low, sn_low, allowed_tokens):
                        filtered_dict[k] = _clean(v, None)
                return filtered_dict

            out: Dict[str, Any] = {}
            for k, v in obj.items():
                ks = k if type(k) is str else str(k)
                if _should_drop_key(ks):
                    continue
                k_low = ks.lower()
                tv = type(v)
                if tv is str:
                    if k_low in allow_keys_set:
                        out[k] = (
                            _PAREN_FIN_CLAUSE_RE.sub("", _FIN_MARGIN_OUTSIDE_RE.sub("", v)).strip()
                            if hide_fin
                            else v
                        )
                    elif k_low in text_keys:
                        out[k] = sanitize_text(
                            v,
                            store_name,
                            hide_financials=hide_fin,
                            own_store_only=own_store,
                        )
                    else:
                        out[k] = v
                elif tv is dict or tv is list:
                    if k_low in allow_keys_set:
                        out[k] = _clean(v, None)
                    else:
                        out[k] = _clean(v, k_low)
                else:
                    out[k] = v
            return out

        if t is list:
            if not obj:
                return []
            if hide_fin and parent_key == "columns":
                res = []
                for item in obj:
                    if type(item) is dict:
                        if is_fin_forbidden(str(item.get("key") or "")) or is_fin_forbidden(str(item.get("label") or "")):
                            continue
                    res.append(_clean(item, None))
                return res

            if hide_fin and parent_key == "adjustments":
                res = []
                for item in obj:
                    if type(item) is dict:
                        aname = str(item.get("name") or "").lower()
                        adetail = str(item.get("detail") or "").lower()
                        if any(w in aname or w in adetail for w in ("presupuesto", "budget", "costo", "margen")):
                            continue
                    res.append(_clean(item, None))
                return res

            if own_store and parent_key == "cities" and store_city_low:
                return [
                    item
                    for item in obj
                    if type(item) is not str or item.strip().lower() in (store_city_low, "todas")
                ]

            if hide_fin and parent_key in ("missing_fields", "uncertified_fields"):
                return [
                    item
                    for item in obj
                    if type(item) is not str or not is_fin_forbidden(item)
                ]

            if own_store and parent_key in per_store_lists:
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
                            if store_id is None or int(item_sid) != store_id:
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
