"""Rutas REST del Complemento: Sesión de Compra por Categoría, Canasta de Importación,
Tablero de Pendientes de Decisión y Aprendizaje del Sugerido.
"""

from __future__ import annotations

from flask import Blueprint, g, request

from connectors.odoo_adapter import get_odoo_adapter
from db import rows_to_dicts
from engines.purchase_session_engine import (
    authorize_session_budget_override,
    bulk_select_session_lines,
    close_import_basket_to_preview,
    close_session,
    compute_session_totals,
    get_category_schedule,
    get_learning_calibration_map,
    get_session_detail,
    list_import_baskets,
    list_pending_red_decisions,
    open_or_get_session,
    remove_import_basket_line,
    resolve_pending_red_decision,
    return_proposal_with_comment,
    send_session_to_preview,
    update_session_line,
)
from routes import (
    auth_required,
    get_cached_panel_rows,
    get_db,
    invalidate_caches,
    json_ok,
    trigger_recompute,
)
from security import PermissionDeniedError, authorize_action, record_audit

purchase_sessions_bp = Blueprint("purchase_sessions_api", __name__)

_PURCHASE_VIEW_ROLES = frozenset({"compras", "direccion", "gerente_comercial", "administrador"})


def _require_purchase_view_role(user):
    if str((user or {}).get("role") or "").lower() not in _PURCHASE_VIEW_ROLES:
        raise PermissionDeniedError("Tu perfil no tiene acceso al módulo de sesiones de compra.")


@purchase_sessions_bp.route("/api/purchase-sessions/schedule", methods=["GET"])
@auth_required("panel_maestro")
def get_schedule():
    conn = get_db()
    user = g.current_user
    _require_purchase_view_role(user)
    panel_rows, _, _ = get_cached_panel_rows(conn)
    data = get_category_schedule(conn, panel_rows)
    return json_ok(data, user)


@purchase_sessions_bp.route("/api/purchase-sessions", methods=["GET"])
@auth_required("panel_maestro")
def list_sessions():
    conn = get_db()
    user = g.current_user
    _require_purchase_view_role(user)
    cat = (request.args.get("category") or "").strip()
    status = (request.args.get("status") or "").strip()
    kind = (request.args.get("kind") or "semanal").strip()

    sql = "SELECT * FROM purchase_sessions WHERE 1=1"
    args = []
    if kind:
        sql += " AND kind = ?"
        args.append(kind)
    if cat:
        sql += " AND category = ?"
        args.append(cat)
    if status:
        sql += " AND status = ?"
        args.append(status)
    sql += " ORDER BY id DESC LIMIT 50"
    rows = rows_to_dicts(conn.execute(sql, args).fetchall())
    return json_ok({"sessions": rows}, user)


@purchase_sessions_bp.route("/api/purchase-sessions/open", methods=["POST"])
@auth_required("panel_maestro")
def open_session_route():
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    authorize_action(conn, user, "purchase_session_manage", reason="Apertura de sesión de compra")
    panel_rows, _, _ = get_cached_panel_rows(conn)
    category = (data.get("category") or "").strip()
    if not category:
        sched = get_category_schedule(conn, panel_rows)
        category = sched.get("default_category") or ""
    res = open_or_get_session(
        conn,
        category=category,
        panel_rows=panel_rows,
        user=user,
        force_new=bool(data.get("force_new")),
    )
    conn.commit()
    return json_ok(res, user, status=201)


@purchase_sessions_bp.route("/api/purchase-sessions/<int:session_id>", methods=["GET"])
@auth_required("panel_maestro")
def get_session_route(session_id: int):
    conn = get_db()
    user = g.current_user
    _require_purchase_view_role(user)
    panel_rows, _, budgets_by_cat = get_cached_panel_rows(conn)
    res = get_session_detail(conn, session_id, panel_rows=panel_rows, budgets_by_cat=budgets_by_cat)
    return json_ok(res, user)


@purchase_sessions_bp.route("/api/purchase-sessions/<int:session_id>/totals", methods=["GET"])
@auth_required("panel_maestro")
def get_session_totals_route(session_id: int):
    conn = get_db()
    user = g.current_user
    _require_purchase_view_role(user)
    _, _, budgets_by_cat = get_cached_panel_rows(conn)
    totals = compute_session_totals(conn, session_id, budgets_by_cat=budgets_by_cat)
    return json_ok({"totals": totals}, user)


@purchase_sessions_bp.route("/api/purchase-sessions/<int:session_id>/lines/<int:line_id>", methods=["PATCH"])
@auth_required("panel_maestro")
def patch_session_line_route(session_id: int, line_id: int):
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    panel_rows, _, _ = get_cached_panel_rows(conn)
    res = update_session_line(
        conn,
        session_id=session_id,
        line_id=line_id,
        payload=data,
        user=user,
        panel_rows=panel_rows,
    )
    conn.commit()
    return json_ok(res, user)


@purchase_sessions_bp.route("/api/purchase-sessions/<int:session_id>/select", methods=["POST"])
@auth_required("panel_maestro")
def bulk_select_route(session_id: int):
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    panel_rows, _, _ = get_cached_panel_rows(conn)
    res = bulk_select_session_lines(
        conn,
        session_id=session_id,
        action=data.get("action") or "",
        filters=data.get("filters") or {},
        user=user,
        panel_rows=panel_rows,
    )
    conn.commit()
    return json_ok(res, user)


@purchase_sessions_bp.route("/api/purchase-sessions/<int:session_id>/budget-override", methods=["POST"])
@auth_required("presupuesto")
def budget_override_route(session_id: int):
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    res = authorize_session_budget_override(
        conn,
        session_id=session_id,
        user=user,
        password=data.get("password"),
        reason=data.get("reason"),
        authorized_limit=data.get("authorized_limit"),
    )
    conn.commit()
    return json_ok(res, user)


@purchase_sessions_bp.route("/api/purchase-sessions/<int:session_id>/preview", methods=["POST"])
@auth_required("panel_maestro")
def send_to_preview_route(session_id: int):
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    res = send_session_to_preview(
        conn,
        session_id=session_id,
        user=user,
        notes=data.get("notes") or "",
        idempotency_key=data.get("idempotency_key"),
    )
    conn.commit()
    invalidate_caches()
    return json_ok(res, user, status=201)


@purchase_sessions_bp.route("/api/purchase-sessions/<int:session_id>/close", methods=["POST"])
@auth_required("panel_maestro")
def close_session_route(session_id: int):
    conn = get_db()
    user = g.current_user
    res = close_session(conn, session_id=session_id, user=user)
    conn.commit()
    invalidate_caches()
    return json_ok(res, user)


@purchase_sessions_bp.route("/api/purchase-pending-decisions", methods=["GET"])
@auth_required("panel_maestro")
def get_pending_decisions_route():
    conn = get_db()
    user = g.current_user
    _require_purchase_view_role(user)
    cat = (request.args.get("category") or "").strip() or None
    items = list_pending_red_decisions(conn, category=cat)
    return json_ok({"items": items, "count": len(items)}, user)


@purchase_sessions_bp.route("/api/purchase-pending-decisions/<int:line_id>/resolve", methods=["POST"])
@auth_required("panel_maestro")
def resolve_pending_decision_route(line_id: int):
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    res = resolve_pending_red_decision(
        conn,
        line_id=line_id,
        decision=data.get("decision") or "",
        reason_code=data.get("reason_code") or "",
        reason_text=data.get("reason_text") or "",
        review_date=data.get("review_date"),
        user=user,
    )
    conn.commit()
    return json_ok(res, user)


@purchase_sessions_bp.route("/api/import-baskets", methods=["GET"])
@auth_required("panel_maestro")
def get_import_baskets_route():
    conn = get_db()
    user = g.current_user
    _require_purchase_view_role(user)
    baskets = list_import_baskets(conn)
    return json_ok({"baskets": baskets}, user)


@purchase_sessions_bp.route("/api/import-baskets/<int:supplier_id>/lines/<int:line_id>", methods=["DELETE"])
@auth_required("panel_maestro")
def delete_import_basket_line_route(supplier_id: int, line_id: int):
    conn = get_db()
    user = g.current_user
    res = remove_import_basket_line(conn, supplier_id=supplier_id, line_id=line_id, user=user)
    conn.commit()
    return json_ok(res, user)


@purchase_sessions_bp.route("/api/import-baskets/<int:supplier_id>/close", methods=["POST"])
@auth_required("panel_maestro")
def close_import_basket_route(supplier_id: int):
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    res = close_import_basket_to_preview(
        conn,
        supplier_id=supplier_id,
        user=user,
        password=data.get("password"),
        reason=data.get("reason"),
    )
    conn.commit()
    invalidate_caches()
    return json_ok(res, user, status=201)


@purchase_sessions_bp.route("/api/purchase-learning", methods=["GET"])
@auth_required("panel_maestro")
def get_purchase_learning_route():
    conn = get_db()
    user = g.current_user
    _require_purchase_view_role(user)
    cal_map = get_learning_calibration_map(conn)
    return json_ok({"items": list(cal_map.values())}, user)


@purchase_sessions_bp.route("/api/proposals/<int:proposal_id>/return", methods=["POST"])
@auth_required("presupuesto")
def return_proposal_route(proposal_id: int):
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    res = return_proposal_with_comment(
        conn,
        proposal_id=proposal_id,
        user=user,
        password=data.get("password"),
        comment=data.get("comment") or data.get("reason"),
    )
    conn.commit()
    invalidate_caches()
    return json_ok(res, user)


@purchase_sessions_bp.route("/api/purchase-orders/<int:po_id>/confirm", methods=["POST"])
@auth_required("presupuesto")
def confirm_draft_po_route(po_id: int):
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    auth_info = authorize_action(
        conn,
        user,
        "po_confirm",
        password=data.get("password"),
        reason=data.get("reason") or "Confirmación de OC en borrador",
    )
    doc = get_odoo_adapter().confirm_draft_rfq(
        conn,
        po_id=po_id,
        confirmed_by=user["username"],
        reason=auth_info["reason"],
        on_behalf_of=auth_info["on_behalf_of"],
    )
    record_audit(
        conn,
        user=user,
        entity_type="purchase_order",
        entity_id=po_id,
        field_name="status",
        old_value="draft",
        new_value="open",
        reason=auth_info["reason"],
        on_behalf_of=auth_info["on_behalf_of"],
    )
    conn.commit()
    trigger_recompute(conn)
    return json_ok({"ok": True, "po": doc}, user)
