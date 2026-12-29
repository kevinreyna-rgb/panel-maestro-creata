"""Helpers compartidos, caché en RAM O(1), ETag/304 y registro de blueprints REST."""

from __future__ import annotations

import functools
import gzip
import hashlib
import json
import sqlite3
import threading
from collections import OrderedDict
from typing import Any, Callable, Dict, Optional, Tuple

from flask import Flask, Response, current_app, g, jsonify, request, session

from db import get_connection
from security import (
    AuthenticationFailedError,
    SecurityError,
    can_manage_accounts,
    check_panel_access,
    check_space_access,
    get_user_by_id,
    invalidate_role_permissions_cache,
    is_session_version_valid,
    is_system_owner,
    sanitize_payload_for_user,
)

# ---------------------------------------------------------------------------
# Cachés en RAM (thread-safe, estrictamente aislados por db_path y rol/tienda)
# ---------------------------------------------------------------------------

_CACHE_LOCK = threading.RLock()
_LOCAL_MUTATION_EPOCH: Dict[str, int] = {}
_PIPELINE_MEM_CACHE: Dict[str, Dict[str, Any]] = {}
_PANEL_LIST_CACHE: Dict[str, Dict[str, Any]] = {}
_COLUMNS_CACHE: Dict[Tuple[Any, ...], Any] = {}
_RESPONSE_CACHE: "OrderedDict[Tuple[Any, ...], Dict[str, Any]]" = OrderedDict()
_RESPONSE_CACHE_MAX = 256


def _db_key(db_path: Optional[str] = None) -> str:
    return str(db_path if db_path is not None else (current_app.config.get("DB_PATH") or ""))


def invalidate_caches(db_path: Optional[str] = None) -> None:
    """Invalida los cachés en RAM tras cualquier mutación en la BD (mantiene consistencia inmediata)."""
    key = _db_key(db_path)
    invalidate_role_permissions_cache(key if db_path is not None else None)
    with _CACHE_LOCK:
        _LOCAL_MUTATION_EPOCH[key] = _LOCAL_MUTATION_EPOCH.get(key, 0) + 1
        _PIPELINE_MEM_CACHE.pop(key, None)
        _PANEL_LIST_CACHE.pop(key, None)
        for ck in [k for k in _COLUMNS_CACHE if k[0] == key]:
            _COLUMNS_CACHE.pop(ck, None)
        for rk in [k for k in _RESPONSE_CACHE if k[0] == key]:
            _RESPONSE_CACHE.pop(rk, None)


def get_db_state_stamp(conn: sqlite3.Connection, db_path: Optional[str] = None) -> Tuple[Any, ...]:
    """Firma O(1) del estado actual de la BD (~3-5 ms sobre DriveFS, SIN escanear `metrics_json`)."""
    key = _db_key(db_path)
    with _CACHE_LOCK:
        local_epoch = _LOCAL_MUTATION_EPOCH.get(key, 0)

    audit_row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM audit_log").fetchone()
    max_audit = int(audit_row[0]) if audit_row else 0

    pc_row = conn.execute(
        "SELECT product_id, computed_at FROM panel_cache ORDER BY product_id DESC LIMIT 1"
    ).fetchone()
    last_pid = int(pc_row[0]) if pc_row else 0
    last_comp = pc_row[1] if pc_row else ""

    try:
        sr_row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM sync_runs").fetchone()
        max_sync = int(sr_row[0]) if sr_row else 0
    except sqlite3.OperationalError:
        max_sync = 0

    return (key, local_epoch, max_audit, last_pid, last_comp, max_sync)


def get_db() -> sqlite3.Connection:
    """Devuelve la conexión SQLite del request actual (respeta `DB_PATH` de config)."""
    conn = getattr(g, "_panel_db_conn", None)
    if conn is None:
        db_path = current_app.config.get("DB_PATH")
        conn = get_connection(db_path)
        g._panel_db_conn = conn
    return conn


def close_db(exc: Optional[BaseException] = None) -> None:
    conn = getattr(g, "_panel_db_conn", None)
    if conn is not None:
        try:
            conn.close()
        finally:
            g._panel_db_conn = None


def get_current_user(conn: Optional[sqlite3.Connection] = None) -> Optional[Dict[str, Any]]:
    """Obtiene el usuario autenticado de la sesión actual validando `active` y `session_version`."""
    user_id = session.get("user_id")
    if not user_id:
        return None
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        session.clear()
        return None
    db_conn = conn or get_db()
    user = get_user_by_id(db_conn, uid)
    if not user or not user.get("active", 1):
        session.clear()
        return None

    sess_sv = session.get("session_version")
    db_sv = int(user.get("session_version") or 1)
    if sess_sv is not None:
        if not is_session_version_valid(user, sess_sv):
            session.clear()
            return None
    elif db_sv > 1:
        session.clear()
        return None
    return user


def require_user(
    space: Optional[str] = None,
    *,
    allow_must_change_password: bool = False,
) -> Dict[str, Any]:
    """Valida sesión activa, bloquea `asesor_ventas` (403), exige cambio de contraseña temporal si aplica y valida espacio."""
    conn = get_db()
    user = get_current_user(conn)
    if not user:
        raise AuthenticationFailedError("Sesión no iniciada.")
    check_panel_access(user, conn=conn)
    if not allow_must_change_password and int(user.get("must_change_password") or 0) == 1:
        raise SecurityError(
            "Debes cambiar tu contraseña temporal antes de continuar.",
            status_code=403,
            code="password_change_required",
        )
    if space:
        check_space_access(user, space, conn=conn)
    return user


def auth_required(
    space: Optional[str] = None,
    *,
    allow_must_change_password: bool = False,
) -> Callable:
    """Decorador estricto de autenticación + RBAC por espacio."""

    def decorator(fn: Callable) -> Callable:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            user = require_user(
                space=space,
                allow_must_change_password=allow_must_change_password,
            )
            g.current_user = user
            return fn(*args, **kwargs)

        return wrapper

    return decorator


def json_ok(
    payload: Any,
    user: Optional[Dict[str, Any]] = None,
    status: int = 200,
    *,
    allow_keys: Optional[Tuple[str, ...]] = None,
):
    """Devuelve respuesta JSON sanitizada por rol (`gerente_tienda` y roles con `hide_financials`/`own_store_only`)."""
    active_user = user if user is not None else getattr(g, "current_user", None)
    db_conn = getattr(g, "_panel_db_conn", None)
    cleaned = (
        sanitize_payload_for_user(payload, active_user, allow_keys=allow_keys, conn=db_conn)
        if active_user
        else payload
    )
    return jsonify(cleaned), status


def _accepts_gzip() -> bool:
    ae = request.headers.get("Accept-Encoding") or ""
    return "gzip" in ae.lower()


def _etag_matches(etag: str) -> bool:
    inm = request.headers.get("If-None-Match") or ""
    if not inm:
        return False
    if inm.strip() == "*":
        return True
    candidates = [t.strip() for t in inm.split(",")]
    bare = etag.removeprefix("W/").strip()
    for c in candidates:
        if c == etag or c.removeprefix("W/").strip() == bare:
            return True
    return False


def cached_json_ok(
    cache_key: str,
    builder_fn: Callable[[], Any],
    user: Optional[Dict[str, Any]] = None,
    *,
    conn: Optional[sqlite3.Connection] = None,
    extra_stamp: Any = None,
    cache_control: str = "private, max-age=0, must-revalidate",
    allow_keys: Optional[Tuple[str, ...]] = None,
) -> Response:
    """Sirve respuestas GET JSON desde caché RAM con ETag/304 y gzip precomputado.

    - Aislado estrictamente por `(db_path, state_stamp, role, store_id, cache_key)`.
    - Garantiza sanitización D3 ANTES de cachear.
    """
    active_user = user if user is not None else getattr(g, "current_user", None)
    db_conn = conn or get_db()
    stamp = get_db_state_stamp(db_conn)
    if active_user:
        raw_custom = active_user.get("custom_permissions_json")
        if isinstance(raw_custom, dict):
            has_custom = bool(raw_custom)
        else:
            has_custom = str(raw_custom or "").strip() not in ("", "{}")
        role_scope = (
            active_user["role"],
            active_user.get("store_id"),
            is_system_owner(active_user),
            can_manage_accounts(active_user),
            active_user["id"] if has_custom else None,
        )
    else:
        role_scope = ("anon", None, False, False, None)
    full_key = (stamp[0], stamp, extra_stamp, role_scope, cache_key)

    with _CACHE_LOCK:
        entry = _RESPONSE_CACHE.get(full_key)
        if entry is not None:
            _RESPONSE_CACHE.move_to_end(full_key)

    if entry is None:
        payload = builder_fn()
        cleaned = (
            sanitize_payload_for_user(payload, active_user, allow_keys=allow_keys, conn=db_conn)
            if active_user
            else payload
        )
        raw_bytes = json.dumps(
            cleaned,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
        digest = hashlib.sha1(raw_bytes).hexdigest()[:16]
        etag = f'W/"{digest}"'
        gz_bytes = gzip.compress(raw_bytes, compresslevel=5) if len(raw_bytes) >= 512 else None
        entry = {
            "raw": raw_bytes,
            "gz": gz_bytes,
            "etag": etag,
        }
        with _CACHE_LOCK:
            _RESPONSE_CACHE[full_key] = entry
            _RESPONSE_CACHE.move_to_end(full_key)
            while len(_RESPONSE_CACHE) > _RESPONSE_CACHE_MAX:
                _RESPONSE_CACHE.popitem(last=False)

    etag = entry["etag"]
    if _etag_matches(etag):
        resp = Response(status=304)
        resp.headers["ETag"] = etag
        resp.headers["Cache-Control"] = cache_control
        resp.headers["Vary"] = "Accept-Encoding"
        return resp

    if entry["gz"] is not None and _accepts_gzip():
        resp = Response(entry["gz"], status=200, mimetype="application/json; charset=utf-8")
        resp.headers["Content-Encoding"] = "gzip"
        resp.headers["Content-Length"] = str(len(entry["gz"]))
    else:
        resp = Response(entry["raw"], status=200, mimetype="application/json; charset=utf-8")
        resp.headers["Content-Length"] = str(len(entry["raw"]))

    resp.headers["ETag"] = etag
    resp.headers["Cache-Control"] = cache_control
    resp.headers["Vary"] = "Accept-Encoding"
    return resp


def get_cached_panel_rows(conn: sqlite3.Connection) -> Tuple[Any, Dict[int, str], Dict[str, Dict[str, Any]]]:
    """Lee `panel_cache` + `budget_cache` usando firma O(1) en RAM (sin full scan en cada request)."""
    from engines.pipeline import load_cached_budgets, load_cached_panel

    stamp = get_db_state_stamp(conn)
    db_k = stamp[0]
    with _CACHE_LOCK:
        cached = _PANEL_LIST_CACHE.get(db_k)
        if cached and cached["stamp"] == stamp:
            return cached["rows"], cached["sku_by_id"], cached["budgets"]

    rows = load_cached_panel(conn)
    budgets = load_cached_budgets(conn)
    sku_by_id = {r["id"]: r["sku"] for r in rows}
    new_stamp = get_db_state_stamp(conn)
    with _CACHE_LOCK:
        _PANEL_LIST_CACHE[db_k] = {
            "stamp": new_stamp,
            "rows": rows,
            "sku_by_id": sku_by_id,
            "budgets": budgets,
        }
    return rows, sku_by_id, budgets


def get_cached_pipeline(conn: sqlite3.Connection, db_path: Optional[str] = None) -> Dict[str, Any]:
    """Devuelve el resultado completo del pipeline desde caché en RAM (SOLO LECTURA en GETs).

    Delega a `engines.pipeline.get_pipeline_bundle(conn, allow_write=False)` con lock single-flight.
    """
    from engines.pipeline import get_pipeline_bundle

    stamp = get_db_state_stamp(conn, db_path=db_path)
    db_k = stamp[0]
    with _CACHE_LOCK:
        cached = _PIPELINE_MEM_CACHE.get(db_k)
        if cached and cached["stamp"] == stamp:
            return cached["data"]

    data = get_pipeline_bundle(conn, allow_write=(stamp[3] == 0))
    final_stamp = get_db_state_stamp(conn, db_path=db_path)
    with _CACHE_LOCK:
        _PIPELINE_MEM_CACHE[db_k] = {"stamp": final_stamp, "data": data}
        if stamp[3] == 0 and (not _PANEL_LIST_CACHE.get(db_k) or _PANEL_LIST_CACHE[db_k]["stamp"] != final_stamp):
            rows = data.get("panel_rows") or []
            _PANEL_LIST_CACHE[db_k] = {
                "stamp": final_stamp,
                "rows": rows,
                "sku_by_id": {r["id"]: r["sku"] for r in rows},
                "budgets": (data.get("budgets") or {}).get("categories") or {},
            }
    return data


def warm_caches(db_path: str) -> None:
    """Precalienta los cachés del pipeline en RAM en segundo plano al arrancar el servidor."""
    from engines.pipeline import warm_caches as engine_warm_caches

    conn = get_connection(db_path)
    try:
        engine_warm_caches(conn, include_bundle=True)
        get_cached_pipeline(conn, db_path=db_path)
    except Exception:
        pass
    finally:
        conn.close()


def trigger_recompute(conn: sqlite3.Connection) -> Dict[str, Any]:
    """Ejecuta `engines.pipeline.recompute_all(conn)` tras una mutación y actualiza los cachés RAM."""
    from engines.pipeline import recompute_all

    data = recompute_all(conn, write_cache=True)
    db_k = _db_key()
    invalidate_caches(db_k)
    stamp = get_db_state_stamp(conn, db_path=db_k)
    rows = data.get("panel_rows") or []
    with _CACHE_LOCK:
        _PIPELINE_MEM_CACHE[db_k] = {"stamp": stamp, "data": data}
        _PANEL_LIST_CACHE[db_k] = {
            "stamp": stamp,
            "rows": rows,
            "sku_by_id": {r["id"]: r["sku"] for r in rows},
            "budgets": (data.get("budgets") or {}).get("categories") or {},
        }
    return data


def register_blueprints(app: Flask) -> None:
    from .admin_api import admin_bp
    from .auth_api import auth_bp
    from .capture_api import capture_bp
    from .inventory_analysis_api import inventory_analysis_bp
    from .panel_api import panel_bp
    from .purchase_sessions_api import purchase_sessions_bp
    from .workflows_api import workflows_bp

    app.teardown_appcontext(close_db)

    @app.errorhandler(SecurityError)
    def handle_security_error(err: SecurityError):
        return jsonify({"error": str(err), "code": err.code}), err.status_code

    @app.errorhandler(ValueError)
    def handle_value_error(err: ValueError):
        return jsonify({"error": str(err), "code": "validation_error"}), 400

    app.register_blueprint(auth_bp)
    app.register_blueprint(panel_bp)
    app.register_blueprint(workflows_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(capture_bp)
    app.register_blueprint(inventory_analysis_bp)
    app.register_blueprint(purchase_sessions_bp)
