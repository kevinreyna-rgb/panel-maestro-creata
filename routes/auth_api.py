"""Rutas de autenticación, sesión, perfiles de demostración y suplentes (RBAC D3)."""

from __future__ import annotations

import json

from flask import Blueprint, g, jsonify, request, session

from connectors.odoo_adapter import get_odoo_adapter
from db import now_iso
from routes import auth_required, get_current_user, get_db, invalidate_caches
from security import (
    AuthenticationFailedError,
    PermissionDeniedError,
    ROLE_LABELS,
    ValidationSecurityError,
    authorize_action,
    change_user_password,
    check_auth_rate_limit,
    check_panel_access,
    get_active_delegations,
    get_role_capabilities_matrix,
    get_user_by_id,
    get_user_by_username,
    get_user_session_version,
    is_system_owner,
    public_user_view,
    record_audit,
    record_auth_failure,
    reset_auth_rate_limit,
    verify_personal_password,
)
from seed_data import DEMO_USERS_CREDENTIALS
from services.github_photos import get_photo_index

auth_bp = Blueprint("auth_api", __name__)


def _build_user_payload(conn, user):
    delegations = get_active_delegations(conn, user["id"])
    view = public_user_view(user, active_delegations=delegations, conn=conn)
    view["permissions"] = get_role_capabilities_matrix(conn, user)
    try:
        raw_tour = user.get("tour_state_json") or "{}"
        parsed_tour = json.loads(raw_tour) if isinstance(raw_tour, str) else {}
        view["tour_state"] = parsed_tour if isinstance(parsed_tour, dict) else {}
    except Exception:
        view["tour_state"] = {}
    if is_system_owner(user):
        view["is_sandbox"] = get_odoo_adapter().mode == "sandbox"
    return view


def _build_photos_sync_summary():
    photo_status = get_photo_index().get_status()
    return {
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
        "indexed_files": photo_status["indexed_files"],
        "indexed_keys": photo_status["indexed_keys"],
        "indexed_count": photo_status["indexed_files"],
        "last_sync_at": photo_status["last_sync_at"],
        "last_error": photo_status["last_error"],
    }


@auth_bp.route("/api/auth/demo-users", methods=["GET"])
def list_demo_users():
    """Devuelve perfiles demo SOLO si no existen usuarios reales con correo activo (D3)."""
    conn = get_db()
    is_sandbox = get_odoo_adapter().mode == "sandbox"
    real_cnt = int(
        conn.execute(
            "SELECT COUNT(*) FROM users WHERE active = 1 AND username LIKE '%@%'"
        ).fetchone()[0]
    )
    if real_cnt > 0:
        return jsonify({"users": [], "real_users_active": True})

    rows = conn.execute(
        """
        SELECT u.id, u.username, u.full_name, u.role, u.store_id, u.active,
               s.code AS store_code, s.name AS store_name
        FROM users u
        LEFT JOIN stores s ON s.id = u.store_id
        WHERE u.active = 1
        ORDER BY u.id
        """
    ).fetchall()

    demo_passwords = {u["username"]: u["password"] for u in DEMO_USERS_CREDENTIALS}
    users_out = []
    for r in rows:
        item = {
            "id": r["id"],
            "username": r["username"],
            "full_name": r["full_name"],
            "role": r["role"],
            "role_label": ROLE_LABELS.get(r["role"], r["role"]),
            "store_id": r["store_id"],
            "store_code": r["store_code"],
            "store_name": r["store_name"],
            "blocked": r["role"] == "asesor_ventas",
        }
        if is_sandbox and r["username"] in demo_passwords:
            item["demo_password_hint"] = demo_passwords[r["username"]]
        users_out.append(item)

    return jsonify({"users": users_out, "real_users_active": False, "sandbox_mode": is_sandbox})


@auth_bp.route("/api/auth/login", methods=["POST"])
def login():
    """Autenticación real con correo/usuario (o alt_email) y contraseña personal (PBKDF2)."""
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip().lower()
    password = data.get("password") or ""

    if not username or not password:
        raise ValidationSecurityError("Ingresa usuario y contraseña.")

    check_auth_rate_limit("login", username)

    conn = get_db()
    user = get_user_by_username(conn, username)
    if (
        not user
        or int(user.get("active", 0)) != 1
        or not verify_personal_password(user, password, enforce_rate_limit=False)
    ):
        record_auth_failure("login", username)
        raise AuthenticationFailedError("Usuario o contraseña incorrectos.")

    reset_auth_rate_limit("login", username)

    # Bloqueo estricto para asesor_ventas (403)
    check_panel_access(user, conn=conn)

    session.clear()
    session["user_id"] = user["id"]
    session["username"] = user["username"]
    session["role"] = user["role"]
    session_ver = get_user_session_version(user)
    if session_ver is not None:
        session["session_version"] = session_ver
    session.permanent = True

    record_audit(
        conn,
        user=user,
        entity_type="session",
        entity_id=user["id"],
        field_name="login",
        old_value="",
        new_value="sesion_iniciada",
        reason="Inicio de sesión en Panel Maestro",
    )
    conn.commit()

    resp = {
        "ok": True,
        "user": _build_user_payload(conn, user),
        "must_change_password": bool(user.get("must_change_password", 0)),
    }
    if is_system_owner(user):
        resp["sandbox_mode"] = get_odoo_adapter().mode == "sandbox"
        resp["photos_sync"] = _build_photos_sync_summary()
    return jsonify(resp)


@auth_bp.route("/api/auth/change-password", methods=["POST"])
@auth_required(allow_must_change_password=True)
def change_password():
    """Cambia la contraseña personal (obligatorio si `must_change_password = 1`, o voluntario).

    Valida contraseña actual (401), exige ≥6 caracteres y distinta a la actual (400),
    actualiza hash PBKDF2 + `must_change_password = 0` y audita sin texto plano.
    """
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    current_password = data.get("current_password")
    if current_password is None:
        current_password = data.get("old_password")
    new_password = data.get("new_password")
    confirm_password = data.get("confirm_password")

    if confirm_password is not None and str(confirm_password) != str(new_password or ""):
        raise ValidationSecurityError("La confirmación de la nueva contraseña no coincide.")

    result = change_user_password(conn, user, current_password, new_password)
    conn.commit()
    invalidate_caches()

    fresh_user = get_user_by_id(conn, int(user["id"])) or user
    fresh_sv = get_user_session_version(fresh_user)
    if fresh_sv is not None:
        session["session_version"] = fresh_sv
    resp = {
        **result,
        "user": _build_user_payload(conn, fresh_user),
    }
    if is_system_owner(fresh_user):
        resp["sandbox_mode"] = get_odoo_adapter().mode == "sandbox"
    return jsonify(resp)


@auth_bp.route("/api/auth/logout", methods=["POST"])
def logout():
    """Cierra la sesión actual."""
    conn = get_db()
    user = get_current_user(conn)
    if user:
        record_audit(
            conn,
            user=user,
            entity_type="session",
            entity_id=user["id"],
            field_name="logout",
            old_value="sesion_iniciada",
            new_value="sesion_cerrada",
            reason="Cierre de sesión",
        )
        conn.commit()
    session.clear()
    return jsonify({"ok": True})


@auth_bp.route("/api/me", methods=["GET"])
def me():
    """Devuelve el usuario autenticado, su matriz de permisos y estado del entorno."""
    conn = get_db()
    user = get_current_user(conn)
    if not user:
        return jsonify({"authenticated": False, "user": None}), 401

    check_panel_access(user, conn=conn)
    resp = {
        "authenticated": True,
        "user": _build_user_payload(conn, user),
        "must_change_password": bool(user.get("must_change_password", 0)),
    }
    if is_system_owner(user):
        odoo_status = get_odoo_adapter().get_status(conn)
        resp["sandbox_mode"] = odoo_status["is_sandbox"]
        resp["odoo_status"] = odoo_status
        resp["photos_sync"] = _build_photos_sync_summary()
    return jsonify(resp)


@auth_bp.route("/api/auth/delegates", methods=["GET"])
@auth_required("configuracion")
def list_auth_delegates():
    """Lista las suplencias registradas."""
    conn = get_db()
    rows = conn.execute(
        """
        SELECT d.*,
               u1.username AS delegator_username, u1.full_name AS delegator_full_name, u1.role AS delegator_role,
               u2.username AS delegate_username, u2.full_name AS delegate_full_name, u2.role AS delegate_role
        FROM approval_delegates d
        JOIN users u1 ON u1.id = d.delegator_user_id
        JOIN users u2 ON u2.id = d.delegate_user_id
        ORDER BY d.active DESC, d.start_date DESC, d.id DESC
        """
    ).fetchall()
    return jsonify({"delegates": [dict(r) for r in rows]})


@auth_bp.route("/api/auth/delegates", methods=["POST"])
@auth_required("configuracion")
def save_auth_delegate():
    """Crea o desactiva un suplente de aprobación con vigencia de fechas (protegido)."""
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    auth_info = authorize_action(
        conn,
        user,
        "admin_manage_delegates",
        password=data.get("password"),
        reason=data.get("reason"),
    )

    delegate_record_id = data.get("id")
    if delegate_record_id and data.get("action") == "deactivate":
        try:
            rec_id = int(delegate_record_id)
        except (TypeError, ValueError) as exc:
            raise ValidationSecurityError("Identificador de suplencia inválido.") from exc
        existing = conn.execute(
            "SELECT * FROM approval_delegates WHERE id = ?", (rec_id,)
        ).fetchone()
        if not existing:
            raise ValidationSecurityError("Suplencia no encontrada.")

        existing_delegator = get_user_by_id(conn, int(existing["delegator_user_id"]))
        actor_is_owner = is_system_owner(user)
        actor_is_delegator = int(user["id"]) == int(existing["delegator_user_id"])
        actor_is_creator = (
            bool(existing["created_by"])
            and str(existing["created_by"]).strip().lower()
            == str(user["username"]).strip().lower()
        )
        delegator_is_owner = is_system_owner(existing_delegator) if existing_delegator else False
        existing_scope = existing["scope_role"]

        if existing_scope == "direccion":
            can_deactivate = (
                actor_is_owner
                or actor_is_delegator
                or (
                    user["role"] == "direccion"
                    and actor_is_creator
                    and not delegator_is_owner
                )
            )
        else:
            can_deactivate = (
                actor_is_owner
                or actor_is_delegator
                or (user["role"] == "direccion" and not delegator_is_owner)
                or (actor_is_creator and not delegator_is_owner)
            )
        if not can_deactivate:
            raise PermissionDeniedError(
                "No tienes permiso para desactivar esta suplencia."
            )

        conn.execute(
            "UPDATE approval_delegates SET active = 0 WHERE id = ?", (rec_id,)
        )
        record_audit(
            conn,
            user=user,
            entity_type="approval_delegate",
            entity_id=rec_id,
            field_name="active",
            old_value="1",
            new_value="0",
            reason=auth_info["reason"],
            on_behalf_of=auth_info["on_behalf_of"],
        )
        conn.commit()
        invalidate_caches()
        return jsonify({"ok": True, "id": rec_id, "active": False})

    raw_delegator_id = data.get("delegator_user_id") or user["id"]
    raw_delegate_id = data.get("delegate_user_id")
    start_date = (data.get("start_date") or data.get("valid_from") or "").strip()
    end_date = (data.get("end_date") or data.get("valid_to") or "").strip()
    scope_role = (data.get("scope_role") or "").strip()

    if not raw_delegator_id or not raw_delegate_id or not start_date or not end_date:
        raise ValidationSecurityError(
            "Faltan datos obligatorios: titular, suplente, fecha de inicio y fecha de fin."
        )
    try:
        delegator_user_id = int(raw_delegator_id)
        delegate_user_id = int(raw_delegate_id)
    except (TypeError, ValueError) as exc:
        raise ValidationSecurityError("Identificadores de titular o suplente inválidos.") from exc

    if delegator_user_id == delegate_user_id:
        raise ValidationSecurityError("El suplente no puede ser el mismo usuario titular.")
    if start_date > end_date:
        raise ValidationSecurityError("La fecha de inicio no puede ser posterior a la fecha de fin.")

    delegator = get_user_by_id(conn, delegator_user_id)
    delegate = get_user_by_id(conn, delegate_user_id)
    if not delegator or not delegate:
        raise ValidationSecurityError("Titular o suplente no encontrado.")
    if int(delegator.get("active", 0)) != 1 or int(delegate.get("active", 0)) != 1:
        raise ValidationSecurityError("Titular y suplente deben estar activos.")
    if delegate["role"] == "asesor_ventas":
        raise PermissionDeniedError("Un asesor de ventas no puede ser suplente en el Panel Maestro.")

    if not scope_role:
        scope_role = delegator["role"]
    if scope_role not in ("direccion", "gerente_comercial"):
        raise ValidationSecurityError(
            "Solo se pueden configurar suplentes de aprobación para Dirección o Gerente comercial."
        )
    if delegator["role"] != scope_role:
        raise ValidationSecurityError(
            "El rol de suplencia debe coincidir con el rol real del titular."
        )

    actor_is_owner = is_system_owner(user)
    actor_is_titular = int(user["id"]) == int(delegator["id"])
    delegator_is_owner = is_system_owner(delegator)
    if scope_role == "direccion":
        can_create = actor_is_owner or actor_is_titular
    else:
        can_create = (
            actor_is_owner
            or actor_is_titular
            or (user["role"] == "direccion" and not delegator_is_owner)
        )
    if not can_create:
        raise PermissionDeniedError(
            "Solo el titular, Dirección (para sí o subordinados Gerente comercial) o el propietario técnico pueden configurar esta suplencia."
        )

    cur = conn.execute(
        """
        INSERT INTO approval_delegates (
            delegator_user_id, delegate_user_id, scope_role,
            start_date, end_date, active, reason, created_by, created_at
        ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?)
        """,
        (
            delegator_user_id,
            delegate_user_id,
            scope_role,
            start_date,
            end_date,
            auth_info["reason"],
            user["username"],
            now_iso(),
        ),
    )
    new_id = int(cur.lastrowid)
    record_audit(
        conn,
        user=user,
        entity_type="approval_delegate",
        entity_id=new_id,
        field_name="delegate_assigned",
        old_value="",
        new_value=f"{delegate['username']} suple a {delegator['username']} ({scope_role}) {start_date}..{end_date}",
        reason=auth_info["reason"],
        on_behalf_of=auth_info["on_behalf_of"],
    )
    conn.commit()
    invalidate_caches()
    return jsonify(
        {
            "ok": True,
            "delegate": {
                "id": new_id,
                "delegator_user_id": delegator_user_id,
                "delegate_user_id": delegate_user_id,
                "scope_role": scope_role,
                "start_date": start_date,
                "end_date": end_date,
                "active": 1,
            },
        }
    ), 201


@auth_bp.route("/api/auth/ui-state", methods=["POST"])
@auth_required()
def save_ui_state():
    """Guarda preferencias ligeras de interfaz (ej. tutorial visto) por usuario en `users.tour_state_json`."""
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        raise ValidationSecurityError("Formato inválido de estado de interfaz.")

    row = conn.execute("SELECT tour_state_json FROM users WHERE id = ?", (int(user["id"]),)).fetchone()
    try:
        current_state = json.loads((row["tour_state_json"] if row else None) or "{}")
        if not isinstance(current_state, dict):
            current_state = {}
    except Exception:
        current_state = {}

    if "seen_space" in data and isinstance(data["seen_space"], str):
        sp = data["seen_space"].strip()[:40]
        if sp:
            seen_map = current_state.get("seen") if isinstance(current_state.get("seen"), dict) else {}
            seen_map[sp] = True
            current_state["seen"] = seen_map
            current_state["updated_at"] = now_iso()
    if data.get("reset_tour") is True:
        current_state["seen"] = {}
        current_state["updated_at"] = now_iso()

    serialized = json.dumps(current_state, ensure_ascii=False)[:2000]
    conn.execute("UPDATE users SET tour_state_json = ? WHERE id = ?", (serialized, int(user["id"])))
    conn.commit()
    return jsonify({"ok": True, "tour_state": current_state})
