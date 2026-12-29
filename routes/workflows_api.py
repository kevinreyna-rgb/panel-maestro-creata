"""Rutas de flujos operativos: Presupuesto y Pedidos (10.1), Promociones y Descuentos (10.2),
Tiendas e Intercambios (10.3), y Análisis / Clasificación de Picos.
"""

from __future__ import annotations

import html
import json
import math
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

from flask import Blueprint, Response, g, request

from connectors.odoo_adapter import get_odoo_adapter
from db import now_iso, set_param_value, today_iso
from engines import get_as_of_date, load_param_resolver, shift_year_month
from engines.budget_engine import simulate_budget
from engines.discount_engine import DiscountOverrideRequired, validate_discount_assignment
from engines.purchase_session_engine import (
    build_proposal_preview_grouped,
    find_mergeable_draft_pos,
    return_proposal_with_comment,
)
from engines.sales_engine import compute_sales_engine
from routes import (
    auth_required,
    cached_json_ok,
    get_cached_panel_rows,
    get_cached_pipeline,
    get_db,
    invalidate_caches,
    json_ok,
    trigger_recompute,
)
from security import (
    PermissionDeniedError,
    SecurityError,
    ValidationSecurityError,
    authorize_action,
    authorize_field_edit,
    is_system_owner,
    record_audit,
)
from services.github_photos import get_photo_index

workflows_bp = Blueprint("workflows_api", __name__)


def _live_photos(row_or_prod: Dict[str, Any]) -> Dict[str, Optional[str]]:
    idx = get_photo_index()
    info = idx.get_photos_for_product(
        row_or_prod.get("sku", ""),
        photo_key=row_or_prod.get("photo_key"),
        supplier_sku=row_or_prod.get("supplier_sku"),
        product_name=row_or_prod.get("name") or row_or_prod.get("product_name") or "",
        auto_sync=False,
    )
    return {
        "photo_product_url": (info or {}).get("product_photo_url") or row_or_prod.get("photo_product_url"),
        "photo_finish_url": (info or {}).get("finish_photo_url") or row_or_prod.get("photo_finish_url"),
    }


def _format_budget_category(cat_name: str, b: Dict[str, Any]) -> Dict[str, Any]:
    steps_raw = b.get("steps") or {}
    steps = {
        "A": steps_raw.get("A", b.get("A", 0.0)),
        "B": steps_raw.get("B", b.get("B", 0.0)),
        "C": steps_raw.get("C", b.get("C", 0.0)),
        "D": steps_raw.get("D", b.get("D", 0.0)),
        "E": steps_raw.get("E", b.get("E", 0.0)),
        "F": steps_raw.get("F", b.get("F", 0.0)),
        "G": steps_raw.get("G", b.get("G", 0.0)),
        "available": b.get("available", steps_raw.get("available", 0.0)),
    }
    return {
        **b,
        "category": cat_name,
        "steps": steps,
        "cap": b.get("available", 0.0),
        "gross_cap": b.get("gross_cap", 0.0),
        "committed_cost": b.get("committed", steps["C"]),
        "draft_order_cost": b.get("current_order_cost", b.get("suggested_order_cost", 0.0)),
        "used_cost": b.get("used_cost", 0.0),
        "used_pct": b.get("used_pct", 0.0),
        "novelty_reserve": b.get("novelty_reserve_amount", b.get("novelty_reserve", 0.0)),
        "semaphore": b.get("semaphore") or {"color": "verde", "label": "Menos de 80%"},
    }


# ===========================================================================
# 1. PRESUPUESTO Y PEDIDOS (10.1)
# ===========================================================================

@workflows_bp.route("/api/budget", methods=["GET"])
@auth_required("presupuesto")
def get_budget():
    conn = get_db()
    user = g.current_user

    def _build():
        pipe = get_cached_pipeline(conn)
        panel_by_id = pipe["panel_by_product"]

        cats_formatted = [
            _format_budget_category(cat_name, b)
            for cat_name, b in sorted(pipe["budgets"]["categories"].items())
        ]

        release_list = []
        for item in pipe.get("release_list") or []:
            pid = item["product_id"]
            prow = panel_by_id.get(pid, {})
            release_list.append(
                {
                    **item,
                    "id": pid,
                    "photo_product_url": prow.get("photo_product_url") or item.get("photo_product_url"),
                    "photo_finish_url": prow.get("photo_finish_url") or item.get("photo_finish_url"),
                    "trapped_cost": item.get("immobilized_cost", item.get("trapped_cost", 0.0)),
                    "inventory_cost": item.get("immobilized_cost", 0.0),
                    "current_discount_pct": prow.get("current_discount_pct", item.get("current_discount_pct", 20.0)),
                    "suggested_discount_pct": prow.get("suggested_discount_pct", item.get("suggested_discount_pct", 20.0)),
                }
            )

        raw_cal = pipe.get("payment_calendar") or {}
        weeks_out = []
        for w in raw_cal.get("weeks", []):
            freight = round(float(w.get("committed_freight") or 0) + float(w.get("proposed_freight") or 0), 2)
            weeks_out.append(
                {
                    **w,
                    "label": f"{w['week']} ({w.get('week_start', '')})",
                    "committed": float(w.get("committed_merchandise") or 0),
                    "draft": float(w.get("proposed_merchandise") or 0),
                    "freight_and_duties": freight,
                    "freight": freight,
                    "merchandise_payment": round(float(w.get("committed_merchandise") or 0) + float(w.get("proposed_merchandise") or 0), 2),
                    "freight_payment": freight,
                    "total_payment": float(w.get("total") or 0),
                }
            )

        proposals_rows = conn.execute(
            "SELECT * FROM order_proposals ORDER BY id DESC LIMIT 30"
        ).fetchall()
        proposals = [dict(r) for r in proposals_rows]

        summary = {
            "as_of_date": pipe["as_of"],
            "total_gross_cap": round(sum(max(0.0, c["gross_cap"]) for c in cats_formatted), 2),
            "total_available": round(sum(c["steps"]["available"] for c in cats_formatted), 2),
            "total_used_cost": round(sum(c["used_cost"] for c in cats_formatted), 2),
            "total_order_cost": round(sum(c["draft_order_cost"] for c in cats_formatted), 2),
            "payment_grand_total": raw_cal.get("grand_total", 0.0),
        }

        draft_po_rows = conn.execute(
            """
            SELECT po.id, po.po_number, po.odoo_rfq_ref, po.supplier_id, s.name AS supplier_name,
                   po.category, po.order_date, po.current_promised_date, po.cut_window_until,
                   po.status, po.session_id,
                   COUNT(pol.id) AS lines_count,
                   COALESCE(SUM(pol.qty_ordered), 0) AS total_units,
                   COALESCE(SUM(pol.qty_ordered * pol.unit_cost), 0.0) AS subtotal_no_iva
            FROM purchase_orders po
            JOIN suppliers s ON s.id = po.supplier_id
            LEFT JOIN purchase_order_lines pol ON pol.po_id = po.id
            WHERE po.status = 'draft'
            GROUP BY po.id
            ORDER BY po.id DESC
            """
        ).fetchall()
        draft_pos = [
            {
                "id": int(r["id"]),
                "po_number": r["po_number"],
                "odoo_rfq_ref": r["odoo_rfq_ref"],
                "supplier_id": int(r["supplier_id"]),
                "supplier_name": r["supplier_name"],
                "category": r["category"] or "",
                "order_date": r["order_date"],
                "promised_date": r["current_promised_date"],
                "cut_window_until": r["cut_window_until"],
                "status": r["status"],
                "session_id": r["session_id"],
                "lines_count": int(r["lines_count"] or 0),
                "total_units": int(round(float(r["total_units"] or 0))),
                "subtotal_no_iva": round(float(r["subtotal_no_iva"] or 0.0), 2),
            }
            for r in draft_po_rows
        ]

        out_budget = {
            "summary": summary,
            "categories": cats_formatted,
            "release_list": release_list,
            "payment_calendar": weeks_out,
            "freight_breakdown": raw_cal.get("freight_breakdown") or {},
            "payment_calendar_totals": {
                "total_committed": raw_cal.get("total_committed", 0.0),
                "total_proposed": raw_cal.get("total_proposed", 0.0),
                "total_freight": raw_cal.get("total_freight", 0.0),
                "grand_total": raw_cal.get("grand_total", 0.0),
                "freight_breakdown": raw_cal.get("freight_breakdown") or {},
            },
            "proposals": proposals,
            "draft_pos": draft_pos,
            "overdue_orders": pipe.get("overdue_orders") or [],
        }
        if is_system_owner(user):
            out_budget["sandbox_mode"] = get_odoo_adapter().mode == "sandbox"
        return out_budget

    return cached_json_ok("budget", _build, user, conn=conn)


@workflows_bp.route("/api/budget/simulate", methods=["POST"])
@auth_required("presupuesto")
def simulate_budget_route():
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    scenario = (data.get("scenario") or "base").strip().lower()
    growth_pct = data.get("growth_pct")
    overrides = data.get("overrides") or {}
    target_days = overrides.get("target_inventory_days") or overrides.get("inventory_target_days") or data.get("target_days")

    params = load_param_resolver(conn)
    sales_res = compute_sales_engine(conn, params)
    sim = simulate_budget(
        conn,
        params,
        sales_res,
        scenario=scenario,
        target_days=int(target_days) if target_days not in (None, "") else None,
        growth_pct=float(growth_pct) if growth_pct not in (None, "") else None,
        category_overrides=overrides.get("categories") if isinstance(overrides.get("categories"), dict) else None,
    )

    # Adjuntar costo de pedido en curso desde el caché RAM (sin recomputar todo el pipeline)
    _, _, cur_cats = get_cached_panel_rows(conn)
    cats_out = []
    for cat_name, b in sorted(sim["categories"].items()):
        cur_order = float((cur_cats.get(cat_name) or {}).get("current_order_cost") or 0.0)
        used = round(float(b.get("committed") or 0.0) + cur_order, 2)
        gcap = float(b.get("gross_cap") or 0.0)
        used_pct = round((used / gcap * 100.0), 1) if gcap > 0 else (100.0 if used > 0 else 0.0)
        b_copy = dict(b)
        b_copy["current_order_cost"] = cur_order
        b_copy["used_cost"] = used
        b_copy["used_pct"] = used_pct
        cats_out.append(_format_budget_category(cat_name, b_copy))

    return json_ok(
        {
            "scenario": scenario,
            "growth_pct": growth_pct,
            "target_days": target_days,
            "in_memory_only": True,
            "categories": cats_out,
        },
        user,
    )


@workflows_bp.route("/api/budget/apply-simulator", methods=["POST"])
@auth_required("presupuesto")
def apply_budget_simulator():
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    auth_info = authorize_action(
        conn,
        user,
        "budget_apply_simulator",
        password=data.get("password"),
        reason=data.get("reason"),
    )

    growth_pct = data.get("growth_pct")
    overrides = data.get("overrides") or {}
    target_days = overrides.get("target_inventory_days") or overrides.get("inventory_target_days") or data.get("target_days")
    applied: Dict[str, Any] = {}

    if growth_pct not in (None, ""):
        res = set_param_value(conn, "expected_growth_pct", float(growth_pct), updated_by=user["username"])
        record_audit(
            conn,
            user=user,
            entity_type="parameter",
            entity_id=res["id"],
            field_name="expected_growth_pct",
            old_value=res["old_value"],
            new_value=res["new_value"],
            reason=auth_info["reason"],
            on_behalf_of=auth_info["on_behalf_of"],
        )
        applied["expected_growth_pct"] = float(growth_pct)

    if target_days not in (None, ""):
        res = set_param_value(conn, "inventory_target_days", int(target_days), updated_by=user["username"])
        record_audit(
            conn,
            user=user,
            entity_type="parameter",
            entity_id=res["id"],
            field_name="inventory_target_days",
            old_value=res["old_value"],
            new_value=res["new_value"],
            reason=auth_info["reason"],
            on_behalf_of=auth_info["on_behalf_of"],
        )
        applied["inventory_target_days"] = int(target_days)

    conn.commit()
    trigger_recompute(conn)
    return json_ok({"ok": True, "applied": applied}, user)


@workflows_bp.route("/api/proposals/submit", methods=["POST"])
@auth_required("presupuesto")
def submit_proposal():
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    auth_info = authorize_action(conn, user, "proposal_submit", reason=data.get("notes") or "Envío de pedido a aprobación")

    pipe = get_cached_pipeline(conn)
    req_ids = data.get("product_ids")
    id_filter = {int(x) for x in req_ids} if isinstance(req_ids, list) and req_ids else None

    candidate_rows = []
    for r in pipe["panel_rows"]:
        if id_filter is not None and r["id"] not in id_filter:
            continue
        if float(r.get("order_qty") or 0) > 0:
            candidate_rows.append(r)

    if not candidate_rows:
        raise ValidationSecurityError("No hay productos con cantidad a pedir mayor a cero para enviar a aprobación.")

    now = now_iso()
    today = today_iso()
    categories = sorted({r["category"] for r in candidate_rows})
    cat_label = categories[0] if len(categories) == 1 else "Múltiples categorías"
    total_cost = round(sum(float(r.get("order_cost") or 0) for r in candidate_rows), 2)
    total_cbm = round(sum(float(r.get("order_cbm") or 0) for r in candidate_rows), 2)
    oob_cnt = sum(1 for r in candidate_rows if r.get("out_of_budget"))

    cur = conn.execute(
        """
        INSERT INTO order_proposals (
            cycle_name, category, status, submitted_by, submitted_at,
            total_cost_landed, total_cbm, out_of_budget_lines_count, created_at
        ) VALUES (?, ?, 'enviado', ?, ?, ?, ?, ?, ?)
        """,
        (
            f"Pedido {today}",
            cat_label,
            user["username"],
            now,
            total_cost,
            total_cbm,
            oob_cnt,
            now,
        ),
    )
    prop_id = int(cur.lastrowid)

    for r in candidate_rows:
        conn.execute(
            """
            INSERT INTO order_proposal_lines (
                proposal_id, product_id, supplier_id, suggested_qty, requested_qty,
                unit_cost, landed_unit_cost, cbm_total, is_exhibition_line,
                is_out_of_budget, line_status, line_reason, edited_by, edited_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pendiente', ?, ?, ?)
            """,
            (
                prop_id,
                r["id"],
                r["supplier_id"],
                float(r.get("suggested_order_qty") or 0),
                float(r.get("order_qty") or 0),
                float(r.get("supplier_cost") or 0),
                float(r.get("landed_cost") or 0),
                float(r.get("order_cbm") or 0),
                1 if float(r.get("exhibition_pieces_added") or 0) > 0 else 0,
                1 if r.get("out_of_budget") else 0,
                r.get("why_replenish") or "",
                r.get("manual_order_qty_by"),
                r.get("manual_order_qty_at"),
            ),
        )

    record_audit(
        conn,
        user=user,
        entity_type="order_proposal",
        entity_id=prop_id,
        field_name="status",
        old_value="borrador",
        new_value="enviado",
        reason=auth_info["reason"] or "Envío de pedido a aprobación de Dirección",
        on_behalf_of=auth_info["on_behalf_of"],
    )
    conn.commit()
    invalidate_caches()

    return json_ok(
        {
            "ok": True,
            "proposal": {
                "id": prop_id,
                "cycle_name": f"Pedido {today}",
                "category": cat_label,
                "status": "enviado",
                "lines_count": len(candidate_rows),
                "total_cost": total_cost,
                "total_cbm": total_cbm,
                "out_of_budget_lines_count": oob_cnt,
            },
        },
        user,
        status=201,
    )


@workflows_bp.route("/api/proposals/preview", methods=["GET"])
@auth_required("presupuesto")
def preview_proposal():
    conn = get_db()
    user = g.current_user
    prop_id = request.args.get("proposal_id")

    if prop_id and prop_id.isdigit():
        prop = conn.execute("SELECT * FROM order_proposals WHERE id = ?", (int(prop_id),)).fetchone()
    else:
        prop = conn.execute(
            "SELECT * FROM order_proposals WHERE status = 'enviado' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if not prop:
            prop = conn.execute("SELECT * FROM order_proposals ORDER BY id DESC LIMIT 1").fetchone()

    if not prop:
        return json_ok({"proposal": None, "suppliers": [], "lines": [], "total_cost": 0, "total_units": 0, "total_cbm": 0}, user)

    grouped = build_proposal_preview_grouped(conn, int(prop["id"]), photo_resolver=_live_photos)
    return json_ok(grouped, user)


@workflows_bp.route("/api/proposals/<int:proposal_id>/decide", methods=["POST"])
@auth_required("presupuesto")
def decide_proposal(proposal_id: int):
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}

    decision = (data.get("decision") or "aprobar").strip().lower()
    if decision == "devolver":
        res_ret = return_proposal_with_comment(
            conn,
            proposal_id=proposal_id,
            user=user,
            password=data.get("password"),
            comment=data.get("comment") or data.get("reason"),
        )
        conn.commit()
        invalidate_caches()
        return json_ok(res_ret, user)

    auth_info = authorize_action(
        conn,
        user,
        "proposal_decide",
        password=data.get("password"),
        reason=data.get("reason"),
    )

    prop = conn.execute("SELECT * FROM order_proposals WHERE id = ?", (proposal_id,)).fetchone()
    if not prop:
        return json_ok({"error": "Propuesta no encontrada.", "code": "not_found"}, user, status=404)
    if prop["status"] != "enviado":
        raise SecurityError(
            f"La propuesta #{proposal_id} ya fue procesada (estado actual: {prop['status']}).",
            status_code=409,
            code="already_decided",
        )

    if decision not in ("aprobar", "ajustar", "rechazar"):
        raise ValidationSecurityError("Decisión inválida: usa aprobar, ajustar, rechazar o devolver.")

    # Bloqueo atómico de escritura C1: reclamar la propuesta en estado 'enviado' dentro de la transacción
    cur_claim = conn.execute(
        "UPDATE order_proposals SET decided_by = ? WHERE id = ? AND status = 'enviado'",
        (user["username"], proposal_id),
    )
    if cur_claim.rowcount != 1:
        raise SecurityError(
            f"La propuesta #{proposal_id} ya fue procesada (estado actual: {prop['status']}).",
            status_code=409,
            code="already_decided",
        )

    line_decisions_raw = data.get("line_decisions") or []
    ld_by_id = {str(ld.get("line_id")): ld for ld in line_decisions_raw if ld.get("line_id") is not None}

    lines_rows = conn.execute(
        """
        SELECT l.*, p.sku, p.production_days
        FROM order_proposal_lines l
        JOIN products p ON p.id = l.product_id
        WHERE l.proposal_id = ?
        """,
        (proposal_id,),
    ).fetchall()

    approved_lines_for_rfq: List[Dict[str, Any]] = []
    any_rejected = False
    any_approved = False

    for lr in lines_rows:
        l = dict(lr)
        ld = ld_by_id.get(str(l["id"]))
        line_dec = "rechazar" if decision == "rechazar" else (ld.get("decision", "aprobar") if ld else "aprobar")
        line_dec = str(line_dec).strip().lower()

        if line_dec == "rechazar":
            any_rejected = True
            conn.execute(
                "UPDATE order_proposal_lines SET approved_qty = 0, line_status = 'rechazada', line_reason = ? WHERE id = ?",
                (auth_info["reason"], l["id"]),
            )
            if l.get("session_line_id"):
                conn.execute(
                    """
                    UPDATE purchase_session_lines
                    SET state = 'descartado', reason_code = 'rechazado_direccion',
                        reason_text = ?, updated_by = ?, updated_at = ?, version = version + 1
                    WHERE id = ?
                    """,
                    (auth_info["reason"], user["username"], now_iso(), l["session_line_id"]),
                )
            record_audit(
                conn,
                user=user,
                entity_type="order_proposal_line",
                entity_id=l["id"],
                product_id=l["product_id"],
                field_name="proposal_decision",
                old_value=l["requested_qty"],
                new_value=0,
                reason=f"Rechazada: {auth_info['reason']}",
                on_behalf_of=auth_info["on_behalf_of"],
            )
            continue

        raw_qty = None
        if ld is not None:
            raw_qty = ld.get("approved_qty") if ld.get("approved_qty") is not None else ld.get("qty")
        app_qty = float(raw_qty) if raw_qty is not None else float(l["requested_qty"])
        if app_qty <= 0:
            any_rejected = True
            conn.execute(
                "UPDATE order_proposal_lines SET approved_qty = 0, line_status = 'rechazada' WHERE id = ?",
                (l["id"],),
            )
            if l.get("session_line_id"):
                conn.execute(
                    """
                    UPDATE purchase_session_lines
                    SET state = 'descartado', reason_code = 'rechazado_direccion',
                        reason_text = ?, updated_by = ?, updated_at = ?, version = version + 1
                    WHERE id = ?
                    """,
                    (auth_info["reason"], user["username"], now_iso(), l["session_line_id"]),
                )
            continue

        any_approved = True
        lstatus = "ajustada" if abs(app_qty - float(l["requested_qty"])) > 0.001 else "aprobada"
        conn.execute(
            "UPDATE order_proposal_lines SET approved_qty = ?, line_status = ? WHERE id = ?",
            (app_qty, lstatus, l["id"]),
        )
        if l.get("session_line_id"):
            conn.execute(
                """
                UPDATE purchase_session_lines
                SET state = 'aprobado', qty = ?, updated_by = ?, updated_at = ?, version = version + 1
                WHERE id = ?
                """,
                (app_qty, user["username"], now_iso(), l["session_line_id"]),
            )
        record_audit(
            conn,
            user=user,
            entity_type="order_proposal_line",
            entity_id=l["id"],
            product_id=l["product_id"],
            field_name="proposal_decision",
            old_value=l["requested_qty"],
            new_value=app_qty,
            reason=f"{lstatus.capitalize()}: {auth_info['reason']}",
            on_behalf_of=auth_info["on_behalf_of"],
        )
        l["approved_qty"] = app_qty
        approved_lines_for_rfq.append(l)

    sandbox_docs: List[Dict[str, Any]] = []
    if approved_lines_for_rfq:
        raw_merge = data.get("merge_decisions") or {}
        merge_targets: Dict[int, int] = {}
        if isinstance(raw_merge, dict):
            for k_sup, v_po in raw_merge.items():
                if v_po not in (None, "", 0, "new"):
                    try:
                        merge_targets[int(k_sup)] = int(v_po)
                    except (TypeError, ValueError):
                        raise ValidationSecurityError("Identificador inválido en merge_decisions.")
        params_res = load_param_resolver(conn)
        if merge_targets:
            authorize_action(
                conn,
                user,
                "proposal_merge_po",
                password=data.get("password"),
                reason=auth_info["reason"] or "Fusión en OC borrador dentro de ventana de corte",
            )
            # Revalidar ventana de corte, estado draft y proveedor en servidor (Claude C3 + ChatGPT #1/#2)
            eligible_map = find_mergeable_draft_pos(
                conn,
                merge_targets.keys(),
                current_category=prop["category"] or "",
                params=params_res,
            )
            for sid_m, target_po_id in merge_targets.items():
                cand = eligible_map.get(sid_m)
                if not cand or int(cand["po_id"]) != int(target_po_id):
                    raise SecurityError(
                        f"La OC en borrador #{target_po_id} ya no es elegible para fusión (vencida, confirmada o de otro proveedor). Recarga la previsualización.",
                        status_code=409,
                        code="merge_target_invalid",
                    )
        cut_days_map: Dict[int, int] = {}
        for al in approved_lines_for_rfq:
            sid_al = int(al["supplier_id"])
            if sid_al not in cut_days_map:
                srow = conn.execute("SELECT name FROM suppliers WHERE id = ?", (sid_al,)).fetchone()
                sname = srow["name"] if srow else None
                raw_win = params_res("supplier_po_merge_window_days", supplier=sname)
                cut_days_map[sid_al] = 7 if raw_win is None else int(raw_win)
        is_session_prop = bool(prop["session_id"])
        sandbox_docs = get_odoo_adapter().create_draft_rfqs(
            conn,
            proposal_id=proposal_id,
            approved_lines=approved_lines_for_rfq,
            created_by=user["username"],
            on_behalf_of=auth_info["on_behalf_of"],
            po_status="draft" if is_session_prop else "open",
            session_id=int(prop["session_id"]) if is_session_prop else None,
            category=prop["category"] or "",
            cut_window_days_by_supplier=cut_days_map,
            merge_targets_by_supplier=merge_targets,
        )
        # Limpiar ediciones manuales de cantidad en productos ya ordenados
        for al in approved_lines_for_rfq:
            conn.execute(
                "UPDATE products SET manual_order_qty = NULL, manual_order_qty_by = NULL, manual_order_qty_at = NULL WHERE id = ?",
                (al["product_id"],),
            )

    new_prop_status = "rechazado" if not any_approved else ("parcial" if any_rejected else "creado_en_odoo")
    cur_fin = conn.execute(
        """
        UPDATE order_proposals
        SET status = ?, decided_by = ?, decided_at = ?, on_behalf_of = ?, decision_reason = ?
        WHERE id = ? AND status = 'enviado'
        """,
        (new_prop_status, user["username"], now_iso(), auth_info["on_behalf_of"], auth_info["reason"], proposal_id),
    )
    if cur_fin.rowcount != 1:
        conn.rollback()
        raise SecurityError(
            f"La propuesta #{proposal_id} ya fue procesada concurrentemente.",
            status_code=409,
            code="already_decided",
        )
    record_audit(
        conn,
        user=user,
        entity_type="order_proposal",
        entity_id=proposal_id,
        field_name="status",
        old_value=prop["status"],
        new_value=new_prop_status,
        reason=auth_info["reason"],
        on_behalf_of=auth_info["on_behalf_of"],
    )
    conn.commit()
    trigger_recompute(conn)

    return json_ok(
        {
            "ok": True,
            "proposal": {"id": proposal_id, "status": new_prop_status, "decided_by": user["username"], "on_behalf_of": auth_info["on_behalf_of"]},
            "sandbox_docs": sandbox_docs,
        },
        user,
    )


@workflows_bp.route("/api/orders/<int:order_id>/cancel", methods=["POST"])
@auth_required()
def cancel_purchase_order_route(order_id: int):
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    auth_info = authorize_action(
        conn,
        user,
        "po_cancel",
        password=data.get("password"),
        reason=data.get("reason"),
    )

    doc = get_odoo_adapter().cancel_purchase_order(
        conn,
        po_id=order_id,
        created_by=user["username"],
        reason=auth_info["reason"],
        on_behalf_of=auth_info["on_behalf_of"],
    )
    record_audit(
        conn,
        user=user,
        entity_type="purchase_order",
        entity_id=order_id,
        field_name="status",
        old_value="open",
        new_value="cancelled",
        reason=auth_info["reason"],
        on_behalf_of=auth_info["on_behalf_of"],
    )
    conn.commit()
    trigger_recompute(conn)
    return json_ok({"ok": True, "order_id": order_id, "sandbox_doc": doc}, user)


@workflows_bp.route("/api/orders/<int:order_id>/request-date", methods=["POST"])
@auth_required()
def request_order_date_route(order_id: int):
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    auth_info = authorize_action(conn, user, "po_request_date", reason=data.get("note") or "")

    new_date = (data.get("new_expected_date") or data.get("new_promised_date") or "").strip()
    note = (data.get("note") or data.get("comment") or "Seguimiento de nueva fecha compromiso").strip()
    if not new_date:
        raise ValidationSecurityError("Indica la nueva fecha compromiso (YYYY-MM-DD).")

    doc = get_odoo_adapter().reschedule_purchase_order(
        conn,
        po_id=order_id,
        new_promised_date=new_date,
        created_by=user["username"],
        comment=note,
        on_behalf_of=auth_info["on_behalf_of"],
    )
    record_audit(
        conn,
        user=user,
        entity_type="purchase_order",
        entity_id=order_id,
        field_name="current_promised_date",
        old_value="",
        new_value=new_date,
        reason=note,
        on_behalf_of=auth_info["on_behalf_of"],
    )
    conn.commit()
    trigger_recompute(conn)
    return json_ok({"ok": True, "order_id": order_id, "new_expected_date": new_date, "sandbox_doc": doc}, user)


# ===========================================================================
# 2. PROMOCIONES Y DESCUENTOS (10.2)
# ===========================================================================

@workflows_bp.route("/api/promotions", methods=["GET"])
@auth_required("promociones")
def get_promotions():
    conn = get_db()
    user = g.current_user

    def _build():
        pipe = get_cached_pipeline(conn)
        disc = pipe["discounts"]
        panel_by_id = pipe["panel_by_product"]
        as_of = get_as_of_date(conn)

        # Ciclo comercial día 26 al 25
        if as_of.day >= 26:
            cur_start = date(as_of.year, as_of.month, 26)
            ny, nm = shift_year_month(as_of.year, as_of.month, 1)
            cur_end = date(ny, nm, 25)
        else:
            py, pm = shift_year_month(as_of.year, as_of.month, -1)
            cur_start = date(py, pm, 26)
            cur_end = date(as_of.year, as_of.month, 25)
        next_start = cur_end + timedelta(days=1)
        ny2, nm2 = shift_year_month(next_start.year, next_start.month, 1)
        next_end = date(ny2, nm2, 25)

        next_promotion = []
        for r in pipe["panel_rows"]:
            if r["status"] in ("Baja",):
                continue
            next_promotion.append(
                {
                    "id": r["id"],
                    "product_id": r["id"],
                    "sku": r["sku"],
                    "name": r["name"],
                    "supplier_name": r.get("supplier_name"),
                    "category": r["category"],
                    "status": r["status"],
                    "photo_product_url": r.get("photo_product_url"),
                    "photo_finish_url": r.get("photo_finish_url"),
                    "list_price": r.get("list_price"),
                    "supplier_cost": r.get("supplier_cost"),
                    "net_price": r.get("net_price"),
                    "next_net_price": r.get("next_net_price"),
                    "current_discount_pct": r["current_discount_pct"],
                    "suggested_discount_pct": r["suggested_discount_pct"],
                    "next_discount_pct": r["next_discount_pct"],
                    "why_discount": r["why_discount"],
                    "projected_margin_pct": r["next_margin_pct"],
                    "margin_pct": r["margin_pct"],
                    "available_today": r.get("available_today"),
                    "incoming_qty": r.get("incoming_qty"),
                    "next_arrival_date": r.get("next_arrival_date"),
                    "coverage_months": r.get("coverage_months"),
                    "avg_monthly_sales": r.get("avg_monthly_sales"),
                    "sales_6m": r.get("sales_6m"),
                    "analysis_label": r.get("analysis_label"),
                    "analysis_short": r.get("analysis_short"),
                }
            )

        active_adjustments = []
        for adj in disc.get("dynamic_adjustments") or []:
            pid = adj["product_id"]
            prow = panel_by_id.get(pid, {})
            active_adjustments.append(
                {
                    **adj,
                    "id": pid,
                    "sku": prow.get("sku", adj.get("sku", "")),
                    "name": prow.get("name", adj.get("name", "")),
                    "new_discount_pct": adj.get("dynamic_discount_pct", adj.get("suggested_discount_pct")),
                    "reason": adj.get("reason") or adj.get("why") or "",
                }
            )

        slow_mover_clock = []
        for item in disc.get("rezagado_clock") or []:
            pid = item["product_id"]
            prow = panel_by_id.get(pid, {})
            slow_mover_clock.append(
                {
                    **item,
                    "id": pid,
                    "photo_product_url": prow.get("photo_product_url") or item.get("photo_product_url"),
                    "photo_finish_url": prow.get("photo_finish_url") or item.get("photo_finish_url"),
                    "next_step_discount_pct": item.get("next_step_pct"),
                    "remaining_qty": item.get("pieces_remaining", 0),
                    "qty": item.get("pieces_remaining", 0),
                    "recovery_value": item.get("cost_to_recover", 0.0),
                    "inventory_cost": item.get("cost_to_recover", 0.0),
                }
            )

        imp = disc.get("impact_summary") or {}
        impact_summary = {
            "up_count": imp.get("products_up", 0),
            "down_count": imp.get("products_down", 0),
            "same_count": imp.get("products_unchanged", 0),
            "margin_before_pct": imp.get("avg_margin_before_pct", 0.0),
            "margin_after_pct": imp.get("avg_margin_after_pct", 0.0),
            "inventory_cost_to_move": imp.get("inventory_cost_to_move_mxn", 0.0),
        }

        # Calendario de próximos 3 ciclos con llegadas programadas
        cycles = []
        c_start = cur_start
        open_orders = conn.execute(
            """
            SELECT po.po_number, po.current_promised_date, pol.qty_ordered, pol.qty_received, p.sku, p.name AS product_name
            FROM purchase_order_lines pol
            JOIN purchase_orders po ON po.id = pol.po_id
            JOIN products p ON p.id = pol.product_id
            WHERE po.status IN ('draft', 'open', 'partial') AND pol.line_status IN ('open', 'partial')
            ORDER BY po.current_promised_date
            """
        ).fetchall()
        for _ in range(3):
            ey, em = shift_year_month(c_start.year, c_start.month, 1)
            c_end = date(ey, em, 25)
            arrivals = []
            for oo in open_orders:
                pdate = oo["current_promised_date"] or ""
                if c_start.isoformat() <= pdate <= c_end.isoformat():
                    rem = max(0, int(round(float(oo["qty_ordered"]) - float(oo["qty_received"]))))
                    if rem > 0:
                        arrivals.append(
                            {
                                "po_number": oo["po_number"],
                                "sku": oo["sku"],
                                "product_name": oo["product_name"],
                                "qty": rem,
                                "expected_date": pdate,
                            }
                        )
            cycles.append(
                {
                    "label": f"Ciclo {c_start.strftime('%d/%m/%Y')} al {c_end.strftime('%d/%m/%Y')}",
                    "start_date": c_start.isoformat(),
                    "end_date": c_end.isoformat(),
                    "arrivals_count": len(arrivals),
                    "arrivals": arrivals,
                }
            )
            c_start = c_end + timedelta(days=1)

        prev_res = disc.get("previous_promotion_result") or {}
        prev_items = prev_res.get("items") if isinstance(prev_res, dict) else (prev_res if isinstance(prev_res, list) else [])

        batches_rows = conn.execute(
            """
            SELECT b.*, (SELECT COUNT(*) FROM discount_batch_lines l WHERE l.batch_id = b.id) AS items_count
            FROM discount_batches b
            ORDER BY b.id DESC LIMIT 30
            """
        ).fetchall()

        params_res = load_param_resolver(conn)
        ladder_steps = [float(x) for x in (params_res("discount_ladder_steps") or [20, 25, 30, 35, 40, 45, 50, 55, 60])]
        out_promos = {
            "cycle": {
                "label": f"Día 26 al 25 ({cur_start.isoformat()} a {cur_end.isoformat()})",
                "start": cur_start.isoformat(),
                "end": cur_end.isoformat(),
                "next_start_date": next_start.isoformat(),
                "next_end_date": next_end.isoformat(),
            },
            "discount_rules": {
                "ladder": ladder_steps,
                "maestra_max_discount_pct": float(params_res("maestra_max_discount_pct")),
                "maestra_min_margin_pct": float(params_res("maestra_min_margin_pct")),
            },
            "next_promotion": next_promotion,
            "active_adjustments": active_adjustments,
            "slow_mover_clock": slow_mover_clock,
            "impact_summary": impact_summary,
            "calendar": cycles,
            "previous_promotion_result": prev_items,
            "batches": [dict(b) for b in batches_rows],
        }
        if is_system_owner(user):
            out_promos["sandbox_mode"] = get_odoo_adapter().mode == "sandbox"
        return out_promos

    return cached_json_ok("promotions", _build, user, conn=conn)


@workflows_bp.route("/api/promotions/schedule", methods=["POST"])
@auth_required("promociones")
def schedule_promotion():
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}

    auth_info = authorize_action(
        conn,
        user,
        "discount_batch_schedule",
        password=data.get("password"),
        reason=data.get("reason"),
    )

    name = (data.get("name") or "Promoción programada").strip()
    start_date = (data.get("start_date") or "").strip()
    end_date = (data.get("end_date") or "").strip()
    items = data.get("items") or []
    if not start_date or not end_date:
        raise ValidationSecurityError("Indica fecha de inicio y fecha de fin de la promoción.")
    if start_date > end_date:
        raise ValidationSecurityError("La fecha de inicio no puede ser posterior a la fecha de fin.")
    if not isinstance(items, list) or not items:
        raise ValidationSecurityError("Incluye al menos un producto para programar el lote.")

    params = load_param_resolver(conn)
    now = now_iso()
    today = today_iso()
    apply_now = start_date <= today

    # Validar todos los productos antes de crear el lote (rango, escalera y Regla 17.6 Maestra)
    allow_off_ladder = bool(data.get("allow_off_ladder") or data.get("override_ladder"))
    off_ladder_authorized = False
    validated_sched: List[Dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict):
            raise ValidationSecurityError("Cada elemento de 'items' debe ser un objeto válido.")
        try:
            raw_pid = it["product_id"]
            if isinstance(raw_pid, bool):
                raise ValueError("product_id inválido.")
            pid = int(raw_pid)
            raw_disc = it.get("discount_pct", it.get("new_discount_pct", 20))
            if isinstance(raw_disc, bool):
                raise ValueError("Descuento inválido.")
            new_disc = float(raw_disc)
            if not math.isfinite(new_disc):
                raise ValueError("Descuento inválido.")
        except (KeyError, TypeError, ValueError) as exc:
            raise ValidationSecurityError(
                "Cada producto debe incluir 'product_id' entero y un descuento numérico válido."
            ) from exc
        prod = conn.execute("SELECT * FROM products WHERE id = ?", (pid,)).fetchone()
        if not prod:
            continue
        try:
            vres = validate_discount_assignment(dict(prod), new_disc, params, enforce_ladder=True)
        except DiscountOverrideRequired as exc:
            if not allow_off_ladder:
                raise ValidationSecurityError(str(exc)) from exc
            if not off_ladder_authorized:
                authorize_action(
                    conn,
                    user,
                    "discount_off_ladder",
                    password=data.get("password"),
                    reason=data.get("reason"),
                )
                off_ladder_authorized = True
            try:
                vres = validate_discount_assignment(
                    dict(prod),
                    new_disc,
                    params,
                    enforce_ladder=True,
                    override_authorized=True,
                )
            except ValueError as exc2:
                raise ValidationSecurityError(str(exc2)) from exc2
        except ValueError as exc:
            raise ValidationSecurityError(str(exc)) from exc
        validated_sched.append({"prod": prod, "pid": pid, "new_disc": new_disc, "margin_after": vres["margin_after_pct"]})

    if not validated_sched:
        raise ValidationSecurityError("No se encontraron productos válidos para programar el lote.")

    cur = conn.execute(
        """
        INSERT INTO discount_batches (
            name, batch_type, start_date, end_date, status, version,
            created_by, approved_by, on_behalf_of, reason, created_at, updated_at
        ) VALUES (?, 'programada', ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)
        """,
        (
            name,
            start_date,
            end_date,
            "vigente" if apply_now else "programado",
            user["username"],
            user["username"],
            auth_info["on_behalf_of"],
            auth_info["reason"],
            now,
            now,
        ),
    )
    batch_id = int(cur.lastrowid)

    adapter_lines: List[Dict[str, Any]] = []
    for entry in validated_sched:
        prod = entry["prod"]
        pid = entry["pid"]
        new_disc = entry["new_disc"]
        margin_after = entry["margin_after"]

        conn.execute(
            """
            INSERT INTO discount_batch_lines (
                batch_id, product_id, old_discount_pct, suggested_discount_pct,
                new_discount_pct, margin_after_pct, reason, line_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'activo')
            """,
            (batch_id, pid, float(prod["current_discount_pct"]), new_disc, new_disc, margin_after, auth_info["reason"]),
        )
        record_audit(
            conn,
            user=user,
            entity_type="discount_batch",
            entity_id=batch_id,
            product_id=pid,
            field_name="scheduled_discount_pct",
            old_value=prod["current_discount_pct"],
            new_value=new_disc,
            reason=f"Lote '{name}' ({start_date} a {end_date}): {auth_info['reason']}",
            on_behalf_of=auth_info["on_behalf_of"],
        )
        adapter_lines.append({"product_id": pid, "sku": prod["sku"], "new_discount_pct": new_disc})

    sandbox_doc = get_odoo_adapter().schedule_pricelist_batch(
        conn,
        batch_id=batch_id,
        batch_name=name,
        batch_type="programada",
        start_date=start_date,
        end_date=end_date,
        lines=adapter_lines,
        created_by=user["username"],
        on_behalf_of=auth_info["on_behalf_of"],
        apply_immediately=apply_now,
    )
    conn.commit()
    trigger_recompute(conn)

    return json_ok(
        {
            "ok": True,
            "batch": {
                "id": batch_id,
                "name": name,
                "start_date": start_date,
                "end_date": end_date,
                "status": "vigente" if apply_now else "programado",
                "items_count": len(adapter_lines),
            },
            "sandbox_doc": sandbox_doc,
        },
        user,
        status=201,
    )


@workflows_bp.route("/api/promotions/apply-dynamic", methods=["POST"])
@auth_required("promociones")
def apply_dynamic_promotion():
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}

    auth_info = authorize_action(
        conn,
        user,
        "discount_batch_apply",
        password=data.get("password"),
        reason=data.get("reason"),
    )

    items = data.get("items") or []
    if not isinstance(items, list) or not items:
        raise ValidationSecurityError("No se recibieron ajustes dinámicos para aplicar.")

    params = load_param_resolver(conn)
    now = now_iso()
    today = today_iso()

    # Validar tope 35%, escalera y piso de margen 35% en Maestra antes de crear el lote dinámico
    allow_off_ladder = bool(data.get("allow_off_ladder") or data.get("override_ladder"))
    off_ladder_authorized = False
    validated_dyn: List[Dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict):
            raise ValidationSecurityError("Cada elemento de 'items' debe ser un objeto válido.")
        try:
            raw_pid = it["product_id"]
            if isinstance(raw_pid, bool):
                raise ValueError("product_id inválido.")
            pid = int(raw_pid)
            raw_disc = it.get("new_discount_pct", it.get("discount_pct", 20))
            if isinstance(raw_disc, bool):
                raise ValueError("Descuento inválido.")
            new_disc = float(raw_disc)
            if not math.isfinite(new_disc):
                raise ValueError("Descuento inválido.")
        except (KeyError, TypeError, ValueError) as exc:
            raise ValidationSecurityError(
                "Cada producto debe incluir 'product_id' entero y un descuento numérico válido."
            ) from exc
        prod = conn.execute("SELECT * FROM products WHERE id = ?", (pid,)).fetchone()
        if not prod:
            continue
        try:
            vres = validate_discount_assignment(dict(prod), new_disc, params, enforce_ladder=True)
        except DiscountOverrideRequired as exc:
            if not allow_off_ladder:
                raise ValidationSecurityError(str(exc)) from exc
            if not off_ladder_authorized:
                authorize_action(
                    conn,
                    user,
                    "discount_off_ladder",
                    password=data.get("password"),
                    reason=data.get("reason"),
                )
                off_ladder_authorized = True
            try:
                vres = validate_discount_assignment(
                    dict(prod),
                    new_disc,
                    params,
                    enforce_ladder=True,
                    override_authorized=True,
                )
            except ValueError as exc2:
                raise ValidationSecurityError(str(exc2)) from exc2
        except ValueError as exc:
            raise ValidationSecurityError(str(exc)) from exc
        validated_dyn.append({"prod": prod, "pid": pid, "new_disc": new_disc, "margin_after": vres["margin_after_pct"]})

    if not validated_dyn:
        raise ValidationSecurityError("No se encontraron productos válidos para aplicar ajustes dinámicos.")

    cur = conn.execute(
        """
        INSERT INTO discount_batches (
            name, batch_type, start_date, end_date, status, version,
            created_by, approved_by, on_behalf_of, reason, created_at, updated_at
        ) VALUES (?, 'dinamico', ?, ?, 'vigente', 1, ?, ?, ?, ?, ?, ?)
        """,
        (
            f"Ajuste dinámico {today}",
            today,
            today,
            user["username"],
            user["username"],
            auth_info["on_behalf_of"],
            auth_info["reason"],
            now,
            now,
        ),
    )
    batch_id = int(cur.lastrowid)

    adapter_lines = []
    for entry in validated_dyn:
        prod = entry["prod"]
        pid = entry["pid"]
        new_disc = entry["new_disc"]
        margin_after = entry["margin_after"]
        conn.execute(
            """
            INSERT INTO discount_batch_lines (
                batch_id, product_id, old_discount_pct, suggested_discount_pct,
                new_discount_pct, margin_after_pct, reason, line_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'activo')
            """,
            (batch_id, pid, float(prod["current_discount_pct"]), new_disc, new_disc, margin_after, auth_info["reason"]),
        )
        record_audit(
            conn,
            user=user,
            entity_type="product",
            entity_id=pid,
            product_id=pid,
            field_name="current_discount_pct",
            old_value=prod["current_discount_pct"],
            new_value=new_disc,
            reason=f"Ajuste dinámico: {auth_info['reason']}",
            on_behalf_of=auth_info["on_behalf_of"],
        )
        adapter_lines.append({"product_id": pid, "sku": prod["sku"], "new_discount_pct": new_disc})

    sandbox_doc = get_odoo_adapter().schedule_pricelist_batch(
        conn,
        batch_id=batch_id,
        batch_name=f"Ajuste dinámico {today}",
        batch_type="dinamico",
        start_date=today,
        end_date=today,
        lines=adapter_lines,
        created_by=user["username"],
        on_behalf_of=auth_info["on_behalf_of"],
        apply_immediately=True,
    )

    # Comunicado a gerentes de tienda
    conn.execute(
        """
        INSERT INTO communications (comm_type, title, recipients_role, payload_json, batch_id, created_by, created_at)
        VALUES ('discount_change', ?, 'gerente_tienda', ?, ?, ?, ?)
        """,
        (
            f"Ajuste dinámico de descuentos ({len(adapter_lines)} productos)",
            json.dumps(adapter_lines, ensure_ascii=False),
            batch_id,
            user["username"],
            now,
        ),
    )
    conn.commit()
    trigger_recompute(conn)
    return json_ok({"ok": True, "batch_id": batch_id, "applied_count": len(adapter_lines), "sandbox_doc": sandbox_doc}, user)


@workflows_bp.route("/api/promotions/rezagados/<int:product_id>", methods=["POST"])
@auth_required("promociones")
def control_rezagado_clock(product_id: int):
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}

    auth_info = authorize_action(
        conn,
        user,
        "rezagado_clock_control",
        password=data.get("password"),
        reason=data.get("reason"),
    )

    prod = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    if not prod:
        return json_ok({"error": "Producto no encontrado.", "code": "not_found"}, user, status=404)

    action = (data.get("action") or "").strip().lower()
    if action == "pause":
        new_paused = 0 if int(prod["rezagado_clock_paused"] or 0) else 1
        conn.execute("UPDATE products SET rezagado_clock_paused = ? WHERE id = ?", (new_paused, product_id))
        record_audit(
            conn,
            user=user,
            entity_type="product",
            entity_id=product_id,
            product_id=product_id,
            field_name="rezagado_clock_paused",
            old_value=prod["rezagado_clock_paused"],
            new_value=new_paused,
            reason=auth_info["reason"],
            on_behalf_of=auth_info["on_behalf_of"],
        )
    elif action == "advance":
        new_offset = int(prod["rezagado_clock_offset_days"] or 0) + 14
        conn.execute(
            "UPDATE products SET rezagado_clock_offset_days = ?, rezagado_clock_paused = 0 WHERE id = ?",
            (new_offset, product_id),
        )
        record_audit(
            conn,
            user=user,
            entity_type="product",
            entity_id=product_id,
            product_id=product_id,
            field_name="rezagado_clock_offset_days",
            old_value=prod["rezagado_clock_offset_days"],
            new_value=new_offset,
            reason=f"Adelantar reloj +14 días: {auth_info['reason']}",
            on_behalf_of=auth_info["on_behalf_of"],
        )
    elif action == "send_outlet":
        params = load_param_resolver(conn)
        outlet_pct = float(params("outlet_step1_pct"))
        conn.execute(
            "UPDATE products SET status = 'Outlet', current_discount_pct = ? WHERE id = ?",
            (outlet_pct, product_id),
        )
        record_audit(
            conn,
            user=user,
            entity_type="product",
            entity_id=product_id,
            product_id=product_id,
            field_name="status",
            old_value=prod["status"],
            new_value=f"Outlet ({outlet_pct:.0f}%)",
            reason=auth_info["reason"],
            on_behalf_of=auth_info["on_behalf_of"],
        )
    else:
        raise ValidationSecurityError("Acción inválida para reloj de rezagados: usa pause, advance o send_outlet.")

    conn.commit()
    trigger_recompute(conn)
    return json_ok({"ok": True, "product_id": product_id, "action": action}, user)


@workflows_bp.route("/api/promotions/batches/<int:batch_id>/cancel", methods=["POST"])
@auth_required("promociones")
def cancel_promo_batch(batch_id: int):
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}

    auth_info = authorize_action(
        conn,
        user,
        "discount_batch_cancel",
        password=data.get("password"),
        reason=data.get("reason"),
    )

    batch = conn.execute("SELECT * FROM discount_batches WHERE id = ?", (batch_id,)).fetchone()
    if not batch:
        return json_ok({"error": "Lote no encontrado.", "code": "not_found"}, user, status=404)

    conn.execute("UPDATE discount_batches SET status = 'cancelado', updated_at = ? WHERE id = ?", (now_iso(), batch_id))
    conn.execute("UPDATE discount_batch_lines SET line_status = 'cancelado' WHERE batch_id = ?", (batch_id,))
    sandbox_doc = get_odoo_adapter().cancel_pricelist_batch(
        conn,
        batch_id=batch_id,
        batch_name=batch["name"],
        created_by=user["username"],
        reason=auth_info["reason"],
        on_behalf_of=auth_info["on_behalf_of"],
    )
    record_audit(
        conn,
        user=user,
        entity_type="discount_batch",
        entity_id=batch_id,
        field_name="status",
        old_value=batch["status"],
        new_value="cancelado",
        reason=auth_info["reason"],
        on_behalf_of=auth_info["on_behalf_of"],
    )
    conn.commit()
    invalidate_caches()
    return json_ok({"ok": True, "batch_id": batch_id, "status": "cancelado", "sandbox_doc": sandbox_doc}, user)


@workflows_bp.route("/api/promotions/batches/<int:batch_id>/printable", methods=["GET"])
@auth_required("promociones")
def printable_promo_batch(batch_id: int):
    """Genera el archivo HTML imprimible del lote con las 2 fotos (producto y tela/acabado)."""
    conn = get_db()
    batch = conn.execute("SELECT * FROM discount_batches WHERE id = ?", (batch_id,)).fetchone()
    if not batch:
        return Response("<h1>Lote no encontrado</h1>", status=404, mimetype="text/html; charset=utf-8")

    lines = conn.execute(
        """
        SELECT l.*, p.sku, p.photo_key, p.supplier_sku, p.name, p.list_price, p.category, p.status
        FROM discount_batch_lines l
        JOIN products p ON p.id = l.product_id
        WHERE l.batch_id = ?
        ORDER BY p.category, p.name
        """,
        (batch_id,),
    ).fetchall()

    rows_html: List[str] = []
    for r in lines:
        d = dict(r)
        photos = _live_photos(d)
        list_p = float(d["list_price"] or 0.0)
        disc_p = float(d["new_discount_pct"] or 0.0)
        final_p = round(list_p * (1.0 - disc_p / 100.0), 2)
        p_img = (
            f'<img src="{html.escape(photos["photo_product_url"])}" alt="Producto" class="thumb">'
            if photos["photo_product_url"]
            else '<div class="thumb empty">Sin foto</div>'
        )
        f_img = (
            f'<img src="{html.escape(photos["photo_finish_url"])}" alt="Tela o acabado" class="thumb">'
            if photos["photo_finish_url"]
            else '<div class="thumb empty">Sin tela</div>'
        )
        rows_html.append(
            f"""
            <tr>
              <td class="photos">{p_img}{f_img}</td>
              <td><strong>{html.escape(d['name'])}</strong><div class="sku">{html.escape(d['sku'])} · {html.escape(d['category'])}</div></td>
              <td>{html.escape(d['status'])}</td>
              <td class="num">${list_p:,.0f}</td>
              <td class="num">{d['old_discount_pct']:.0f}%</td>
              <td class="num"><strong>{disc_p:.0f}%</strong></td>
              <td class="num"><strong>${final_p:,.0f}</strong></td>
            </tr>
            """
        )

    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M")
    batch_version = int(batch["version"] or 1)
    doc_html = f"""<!doctype html>
<html lang="es-MX">
<head>
<meta charset="utf-8">
<title>{html.escape(batch['name'])} (v{batch_version}) — Lista de precios imprimible</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Raleway:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
  body {{ font-family: 'Raleway', system-ui, -apple-system, sans-serif; color: #252C32; margin: 24px; background: #FFFFFF; }}
  .print-header {{ display: flex; align-items: center; justify-content: space-between; gap: 16px; padding-bottom: 14px; margin-bottom: 16px; border-bottom: 2px solid #A38251; }}
  .brand-logo {{ height: 42px; width: auto; object-fit: contain; display: block; }}
  h1 {{ font-size: 20px; font-weight: 600; margin: 0 0 4px; color: #252C32; }}
  .meta {{ color: #525B63; font-size: 13px; margin: 0; }}
  .btn-print {{ font-family: inherit; background: #A38251; color: #FFFFFF; border: none; border-radius: 6px; padding: 7px 14px; font-size: 13px; font-weight: 600; cursor: pointer; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; font-variant-numeric: tabular-nums; }}
  th, td {{ border: 1px solid #E1DBC5; padding: 8px 10px; vertical-align: middle; }}
  th {{ background: #E8E4DE; color: #252C32; text-align: left; font-weight: 600; }}
  .num {{ text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }}
  .photos {{ display: flex; gap: 6px; }}
  .thumb {{ width: 52px; height: 52px; object-fit: cover; border-radius: 4px; border: 1px solid #E1DBC5; }}
  .thumb.empty {{ display: flex; align-items: center; justify-content: center; font-size: 10px; color: #7B8288; background: #F7F5F2; }}
  .sku {{ color: #646C73; font-size: 11px; margin-top: 2px; }}
  @media print {{ .no-print {{ display: none; }} body {{ margin: 10px; }} }}
</style>
</head>
<body>
  <div class="no-print" style="margin-bottom:12px;">
    <button class="btn-print" onclick="window.print()">Imprimir</button>
  </div>
  <header class="print-header">
    <div>
      <h1>{html.escape(batch['name'])}</h1>
      <div class="meta">
        Versión <strong>v{batch_version}</strong> · Generado: {html.escape(generated_at)}
        · Vigencia: <strong>{html.escape(batch['start_date'])}</strong> al <strong>{html.escape(batch['end_date'])}</strong>
        · Estado: {html.escape(batch['status'])}
        · Precios en pesos mexicanos (MXN) sin IVA · Aprobado por: {html.escape(batch['approved_by'] or batch['created_by'])}
      </div>
    </div>
    <img src="/static/img/logo-creata.png" alt="CREATA Muebles" class="brand-logo">
  </header>
  <table>
    <thead>
      <tr>
        <th>Producto y tela/acabado</th>
        <th>Producto</th>
        <th>Estatus</th>
        <th class="num">Precio lista (sin IVA)</th>
        <th class="num">Descuento anterior</th>
        <th class="num">Nuevo descuento</th>
        <th class="num">Precio final (sin IVA)</th>
      </tr>
    </thead>
    <tbody>
      {''.join(rows_html) or '<tr><td colspan="7">Sin productos en este lote.</td></tr>'}
    </tbody>
  </table>
</body>
</html>"""
    return Response(doc_html, mimetype="text/html; charset=utf-8")


# ===========================================================================
# 3. TIENDAS E INTERCAMBIOS (10.3)
# ===========================================================================

@workflows_bp.route("/api/stores", methods=["GET"])
@auth_required("tiendas")
def get_stores_view():
    conn = get_db()
    user = g.current_user
    req_sid = request.args.get("store_id") or ""
    cache_sid = str(user["store_id"]) if user["role"] == "gerente_tienda" else req_sid

    def _build():
        pipe = get_cached_pipeline(conn)
        exh = pipe["exhibition"]
        panel_by_id = pipe["panel_by_product"]

        all_stores = exh.get("stores") or []
        if user["role"] == "gerente_tienda":
            target_sid = int(user["store_id"])
            visible_stores = [s for s in all_stores if s["id"] == target_sid]
        else:
            target_sid = int(req_sid) if (req_sid and req_sid.isdigit()) else (all_stores[0]["id"] if all_stores else 0)
            visible_stores = all_stores

        selected_store = next((s for s in visible_stores if s["id"] == target_sid), visible_stores[0] if visible_stores else None)

        # Capacidades de exhibición validadas (lectura fresca de `store_capacities`)
        cap_by_store: Dict[int, List[Dict[str, Any]]] = {}
        for cr in conn.execute(
            """
            SELECT store_id, category, capacity_pieces, validated_by, validated_at
            FROM store_capacities
            ORDER BY store_id, category
            """
        ).fetchall():
            cap_by_store.setdefault(int(cr["store_id"]), []).append(
                {
                    "category": cr["category"],
                    "capacity_pieces": int(cr["capacity_pieces"] or 0),
                    "validated_by": cr["validated_by"],
                    "validated_at": cr["validated_at"],
                    "validated": bool(cr["validated_at"]),
                }
            )

        def _with_caps(st: Dict[str, Any]) -> Dict[str, Any]:
            caps = cap_by_store.get(int(st["id"]), [])
            return {
                **st,
                "capacities": [dict(c) for c in caps],
                "capacities_pending": sum(1 for c in caps if not c["validated"]),
            }

        visible_stores = [_with_caps(s) for s in visible_stores]
        selected_store = _with_caps(selected_store) if selected_store else None
        if not selected_store:
            return {
                "stores": [],
                "selected_store": None,
                "occupation": [],
                "my_floor": [],
                "suggested_out": [],
                "suggested_in": [],
                "top_missing": [],
                "exchange_requests": [],
                "cedis_available": [],
                "store_bodega_unexhibited": [],
                "unattended_red_unexhibited_count": 0,
            }
        sid = selected_store["id"]

        # Ocupación vs capacidad (soporta lista o dict por categoría)
        occ_raw = (exh.get("store_occupation") or {}).get(sid, [])
        occupation = []
        if isinstance(occ_raw, dict):
            occ_iter = [{"category": k, **v} for k, v in sorted(occ_raw.items())]
        else:
            occ_iter = list(occ_raw)
        for info in occ_iter:
            cat = info.get("category", "")
            cap = int(info.get("capacity") or 0)
            used = int(info.get("occupied", info.get("on_floor", 0)) or 0)
            pct = round((used / cap * 100.0), 1) if cap > 0 else 0.0
            cap_meta = next((c for c in cap_by_store.get(int(sid), []) if c["category"] == cat), {})
            occupation.append(
                {
                    "category": cat,
                    "occupied": used,
                    "on_floor": used,
                    "capacity": cap,
                    "pct": pct,
                    "validated_by": cap_meta.get("validated_by"),
                    "validated_at": cap_meta.get("validated_at"),
                    "semaphore": "rojo" if used > cap else ("ámbar" if pct >= 85 else "verde"),
                }
            )

        # Productos en piso de esta tienda + disponibles en bodega/CEDIS + sin exhibirse en bodega de tienda
        my_floor = []
        cedis_available = []
        store_bodega_unexhibited = []
        red_pids_for_store: set = set()

        def _store_bod_info(prow: Dict[str, Any]) -> Dict[str, Any]:
            sb_map = prow.get("store_bodega_unexhibited_days") or {}
            entry = sb_map.get(sid) or sb_map.get(str(sid))
            return entry if isinstance(entry, dict) else {}

        for r in pipe["panel_rows"]:
            st_info = (r.get("exhibition_status_by_store_id") or {}).get(sid) or {}
            if not st_info:
                continue
            wh_qty = float(st_info.get("warehouse_qty") or 0)
            cedis_qty = float(r.get("cedis_available") or 0)
            backup = cedis_qty + wh_qty
            bod_info = _store_bod_info(r)
            bod_days = int(bod_info.get("days") or 0)
            bod_var = bod_info.get("variant")
            bod_money = float(bod_info.get("money_stopped") or 0.0)

            if (
                st_info.get("allowed")
                and st_info.get("state") != "En piso"
                and r.get("days_without_display") is not None
                and str(r.get("unexhibited_color") or "").lower() == "rojo"
            ):
                red_pids_for_store.add(int(r["id"]))

            if st_info.get("state") == "En piso":
                s_sales = (r.get("per_store_sales") or {}).get(sid) or (r.get("per_store_sales") or {}).get(str(sid)) or {}
                dns = int(st_info.get("days_on_floor_no_sale") or 0)
                tag = None
                if dns >= 100:
                    tag = "100 días sin venta"
                elif backup <= 0:
                    tag = "Sin respaldo"
                elif r["status"] == "Prueba":
                    tag = "En prueba"
                elif r["is_top"]:
                    tag = "Top"
                my_floor.append(
                    {
                        "id": r["id"],
                        "product_id": r["id"],
                        "sku": r["sku"],
                        "name": r["name"],
                        "category": r["category"],
                        "status": r["status"],
                        "photo_product_url": r.get("photo_product_url"),
                        "photo_finish_url": r.get("photo_finish_url"),
                        "tag": tag,
                        "days_on_floor": dns,
                        "store_sales_units": s_sales.get("units_6m", 0),
                        "current_discount_pct": r["current_discount_pct"],
                        "backup_qty": backup,
                        "warehouse_qty": wh_qty,
                        "floor_qty": st_info.get("floor_qty", 1),
                        "store_bodega_unexhibited_days": 0,
                    }
                )
            elif st_info.get("allowed") and backup > 0 and r["status"] not in ("Baja",):
                item_avail = {
                    "id": r["id"],
                    "product_id": r["id"],
                    "sku": r["sku"],
                    "name": r["name"],
                    "category": r["category"],
                    "status": r["status"],
                    "is_top": bool(r.get("is_top")),
                    "photo_product_url": r.get("photo_product_url"),
                    "photo_finish_url": r.get("photo_finish_url"),
                    "available_qty": backup,
                    "warehouse_qty": wh_qty,
                    "cedis_qty": cedis_qty,
                    "days_without_display": r.get("days_without_display"),
                    "unexhibited_variant": r.get("unexhibited_variant"),
                    "unexhibited_color": r.get("unexhibited_color"),
                    "unexhibited_action": r.get("unexhibited_action"),
                    "unexhibited_money_stopped": r.get("unexhibited_money_stopped", 0.0),
                    "store_bodega_unexhibited_days": bod_days,
                    "store_bodega_unexhibited_variant": bod_var,
                    "store_bodega_unexhibited_money_stopped": bod_money,
                }
                cedis_available.append(item_avail)
                if wh_qty > 0:
                    store_bodega_unexhibited.append(item_avail)

        cedis_available.sort(
            key=lambda x: (
                0 if x.get("days_without_display") is not None else 1,
                -(int(x["days_without_display"]) if x.get("days_without_display") is not None else 0),
                -int(x.get("store_bodega_unexhibited_days") or 0),
                str(x.get("name") or "").lower(),
            )
        )
        store_bodega_unexhibited.sort(
            key=lambda x: (
                -int(x.get("store_bodega_unexhibited_days") or 0),
                -(int(x["days_without_display"]) if x.get("days_without_display") is not None else 0),
                str(x.get("name") or "").lower(),
            )
        )

        def _enrich_store_items(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
            res = []
            for it in items:
                pid = it.get("product_id") or it.get("id")
                prow = panel_by_id.get(pid, {})
                bod_info = _store_bod_info(prow)
                bod_days = it.get("store_bodega_unexhibited_days")
                if bod_days is None:
                    bod_days = int(bod_info.get("days") or 0)
                res.append(
                    {
                        **it,
                        "id": pid,
                        "product_id": pid,
                        "photo_product_url": prow.get("photo_product_url") or it.get("photo_product_url"),
                        "photo_finish_url": prow.get("photo_finish_url") or it.get("photo_finish_url"),
                        "cedis_qty": prow.get("cedis_available", it.get("cedis_qty", 0)),
                        "available_today": prow.get("available_today", 0),
                        "days_without_display": (
                            it["days_without_display"]
                            if "days_without_display" in it
                            else prow.get("days_without_display")
                        ),
                        "unexhibited_variant": (
                            it.get("unexhibited_variant") or prow.get("unexhibited_variant")
                        ),
                        "unexhibited_color": (
                            it.get("unexhibited_color") or prow.get("unexhibited_color")
                        ),
                        "unexhibited_action": (
                            it.get("unexhibited_action") or prow.get("unexhibited_action")
                        ),
                        "unexhibited_money_stopped": (
                            it["unexhibited_money_stopped"]
                            if "unexhibited_money_stopped" in it
                            else prow.get("unexhibited_money_stopped", 0.0)
                        ),
                        "store_bodega_unexhibited_days": int(bod_days or 0),
                        "store_bodega_unexhibited_money_stopped": float(bod_info.get("money_stopped") or 0.0),
                    }
                )
            return res

        suggested_out = _enrich_store_items((exh.get("suggested_out_by_store") or {}).get(sid, []))
        suggested_in = _enrich_store_items((exh.get("suggested_in_by_store") or {}).get(sid, []))
        top_missing = _enrich_store_items((exh.get("top_missing_by_store") or {}).get(sid, []))
        unattended_red_count = int(
            (exh.get("unattended_red_unexhibited_by_store") or {}).get(sid, len(red_pids_for_store))
        )

        # Solicitudes de intercambio de esta tienda (1 sola consulta IN en vez de N+1)
        ex_rows = conn.execute(
            """
            SELECT er.*, s.name AS store_name
            FROM exchange_requests er
            JOIN stores s ON s.id = er.store_id
            WHERE er.store_id = ?
            ORDER BY er.id DESC LIMIT 40
            """,
            (sid,),
        ).fetchall()
        lines_by_req: Dict[int, List[Dict[str, Any]]] = {}
        if ex_rows:
            req_ids = [int(er["id"]) for er in ex_rows]
            ph = ",".join("?" for _ in req_ids)
            all_lines = conn.execute(
                f"""
                SELECT erl.*, p.name AS product_name, p.sku
                FROM exchange_request_lines erl
                JOIN products p ON p.id = erl.product_id
                WHERE erl.request_id IN ({ph})
                """,
                req_ids,
            ).fetchall()
            for l in all_lines:
                lines_by_req.setdefault(int(l["request_id"]), []).append(dict(l))

        exchanges = []
        for er in ex_rows:
            lines = []
            for l in lines_by_req.get(int(er["id"]), []):
                prow = panel_by_id.get(int(l["product_id"]), {})
                lines.append(
                    {
                        **l,
                        "days_without_display": prow.get("days_without_display"),
                        "unexhibited_variant": prow.get("unexhibited_variant"),
                        "unexhibited_color": prow.get("unexhibited_color"),
                    }
                )
            out_names = [f"{l['product_name']} ({l['sku']})" for l in lines if l["direction"] == "sale"]
            in_names = [f"{l['product_name']} ({l['sku']})" for l in lines if l["direction"] == "entra"]
            covered_in_pids = {int(l["product_id"]) for l in lines if l["direction"] == "entra"}
            er_unattended_red = len(red_pids_for_store - covered_in_pids)
            exchanges.append(
                {
                    **dict(er),
                    "out_product_name": ", ".join(out_names) or "—",
                    "in_product_name": ", ".join(in_names) or "—",
                    "lines": lines,
                    "unattended_red_unexhibited_count": er_unattended_red,
                }
            )

        return {
            "stores": visible_stores,
            "selected_store": selected_store,
            "occupation": occupation,
            "my_floor": my_floor,
            "suggested_out": suggested_out,
            "suggested_in": suggested_in,
            "top_missing": top_missing,
            "exchange_requests": exchanges,
            "cedis_available": cedis_available,
            "store_bodega_unexhibited": store_bodega_unexhibited,
            "unattended_red_unexhibited_count": unattended_red_count,
        }

    return cached_json_ok(f"stores:{cache_sid}", _build, user, conn=conn)


@workflows_bp.route("/api/stores/compare", methods=["GET"])
@auth_required("tiendas")
def compare_stores():
    conn = get_db()
    user = g.current_user
    if user["role"] == "gerente_tienda":
        raise PermissionDeniedError("El rol Gerente de tienda no puede consultar otras tiendas.")

    def _build():
        pipe = get_cached_pipeline(conn)
        exh = pipe["exhibition"]
        stores = exh.get("stores") or []

        rows_out = []
        for st in stores:
            sid = st["id"]
            on_floor = 0
            sales_6m = 0.0
            disc_weighted = 0.0
            for r in pipe["panel_rows"]:
                st_info = (r.get("exhibition_status_by_store_id") or {}).get(sid) or {}
                if st_info.get("state") == "En piso":
                    on_floor += 1
                s_sales = (r.get("per_store_sales") or {}).get(sid) or (r.get("per_store_sales") or {}).get(str(sid)) or {}
                u6 = float(s_sales.get("units_6m") or 0.0)
                sales_6m += u6
                disc_weighted += u6 * float(r.get("avg_discount_6m") or r.get("current_discount_pct") or 20.0)

            rows_out.append(
                {
                    "store_id": sid,
                    "store_name": st["name"],
                    "name": st["name"],
                    "format": st["format"],
                    "city": st["city"],
                    "on_floor_count": on_floor,
                    "sales_6m_units": round(sales_6m, 1),
                    "total_units": round(sales_6m, 1),
                    "sales_per_exhibited_set": round(sales_6m / on_floor, 1) if on_floor > 0 else 0.0,
                    "avg_discount_pct": round(disc_weighted / sales_6m, 1) if sales_6m > 0 else 20.0,
                    "floor_sale_pct": st.get("floor_sale_pct", 18.0),
                }
            )

        return {"stores": rows_out, "rows": rows_out}

    return cached_json_ok("stores_compare", _build, user, conn=conn)


@workflows_bp.route("/api/stores/move-floor", methods=["POST"])
@auth_required("tiendas")
def move_store_floor():
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}

    raw_product_id = data.get("product_id")
    raw_store_id = data.get("store_id") or user.get("store_id")
    action = (data.get("action") or "").strip().lower()
    raw_qty = data.get("qty")
    reason = (data.get("reason") or f"Movimiento {action}").strip()

    if not raw_product_id or not raw_store_id:
        raise ValidationSecurityError("Falta producto o tienda para mover exhibición.")
    try:
        if isinstance(raw_store_id, bool) or isinstance(raw_product_id, bool):
            raise ValueError("Identificador inválido.")
        store_id = int(raw_store_id)
        product_id = int(raw_product_id)
    except (TypeError, ValueError) as exc:
        raise ValidationSecurityError("Producto o tienda inválidos.") from exc

    if raw_qty is None or str(raw_qty).strip() == "":
        qty = 1
    else:
        if isinstance(raw_qty, bool):
            raise ValidationSecurityError("La cantidad (qty) debe ser un entero mayor a 0.")
        try:
            qty = int(raw_qty)
        except (TypeError, ValueError) as exc:
            raise ValidationSecurityError("La cantidad (qty) debe ser un entero mayor a 0.") from exc
    if qty <= 0:
        raise ValidationSecurityError("La cantidad (qty) debe ser mayor a 0.")

    auth_info = authorize_action(conn, user, "store_move_floor", target_store_id=store_id, reason=reason)

    prod_row = conn.execute("SELECT id FROM products WHERE id = ?", (product_id,)).fetchone()
    if not prod_row:
        raise ValidationSecurityError("Producto no encontrado.")

    floor_loc = conn.execute(
        "SELECT id FROM locations WHERE store_id = ? AND location_type = 'store_floor' AND active = 1",
        (store_id,),
    ).fetchone()
    wh_loc = conn.execute(
        "SELECT id FROM locations WHERE store_id = ? AND location_type = 'store_warehouse' AND active = 1",
        (store_id,),
    ).fetchone()
    cedis_loc = conn.execute(
        "SELECT id FROM locations WHERE location_type = 'cedis' AND active = 1 LIMIT 1"
    ).fetchone()

    if not floor_loc:
        raise ValidationSecurityError("No se encontró ubicación de Piso para esta tienda.")

    if action == "poner_en_piso":
        # Preferir bodega de la tienda si tiene existencia, si no CEDIS
        src_loc_id = None
        if wh_loc:
            b = conn.execute(
                "SELECT qty_physical FROM inventory_balances WHERE product_id = ? AND location_id = ?",
                (product_id, wh_loc["id"]),
            ).fetchone()
            if b and float(b["qty_physical"]) >= qty:
                src_loc_id = wh_loc["id"]
        if src_loc_id is None and cedis_loc:
            b = conn.execute(
                "SELECT qty_physical FROM inventory_balances WHERE product_id = ? AND location_id = ?",
                (product_id, cedis_loc["id"]),
            ).fetchone()
            if b and float(b["qty_physical"]) >= qty:
                src_loc_id = cedis_loc["id"]
        if src_loc_id is None:
            raise ValidationSecurityError("No hay existencia disponible en bodega de tienda ni en CEDIS para poner en piso.")
        dst_loc_id = floor_loc["id"]
    elif action == "pasar_a_bodega":
        if not wh_loc:
            raise ValidationSecurityError("No se encontró ubicación de Bodega para esta tienda.")
        src_loc_id = floor_loc["id"]
        dst_loc_id = wh_loc["id"]
    else:
        raise ValidationSecurityError("Acción inválida: usa poner_en_piso o pasar_a_bodega.")

    doc = get_odoo_adapter().create_internal_transfer(
        conn,
        transfer_kind=action,
        store_id=store_id,
        lines=[{"product_id": product_id, "qty": qty, "from_location_id": src_loc_id, "to_location_id": dst_loc_id}],
        created_by=user["username"],
        on_behalf_of=auth_info["on_behalf_of"],
        execute_balance_move=True,
    )
    # Registrar evento de piso en `floor_display_events` (Complemento 11 dic Sec. 2)
    try:
        fl_row = conn.execute(
            "SELECT qty_physical FROM inventory_balances WHERE product_id = ? AND location_id = ?",
            (product_id, floor_loc["id"]),
        ).fetchone()
        qty_after_floor = float(fl_row["qty_physical"]) if fl_row else 0.0
        ev_type = "entrada_piso" if action == "poner_en_piso" else "salida_piso"
        ev_date = today_iso()
        conn.execute(
            """
            INSERT INTO floor_display_events (product_id, store_id, event_type, event_date, qty_after, notes, source, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 'panel', ?)
            """,
            (product_id, store_id, ev_type, ev_date, qty_after_floor, reason, now_iso()),
        )
        if action == "pasar_a_bodega":
            net_floor = conn.execute(
                """
                SELECT COALESCE(SUM(ib.qty_physical), 0)
                FROM inventory_balances ib
                JOIN locations l ON l.id = ib.location_id
                WHERE ib.product_id = ? AND l.location_type = 'store_floor'
                """,
                (product_id,),
            ).fetchone()[0]
            if float(net_floor or 0.0) <= 0:
                conn.execute(
                    "UPDATE products SET last_floor_exit_date = ?, unexhibited_since_boot = 0 WHERE id = ?",
                    (ev_date, product_id),
                )
    except Exception:
        pass
    record_audit(
        conn,
        user=user,
        entity_type="inventory_move",
        entity_id=doc["id"],
        product_id=product_id,
        field_name=action,
        old_value=f"loc:{src_loc_id}",
        new_value=f"loc:{dst_loc_id} (qty:{qty})",
        reason=reason,
        on_behalf_of=auth_info["on_behalf_of"],
    )
    conn.commit()
    trigger_recompute(conn)
    return json_ok({"ok": True, "action": action, "sandbox_doc": doc}, user)


@workflows_bp.route("/api/stores/stockout-notice", methods=["POST"])
@auth_required("tiendas")
def notify_stockout():
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}
    raw_product_id = data.get("product_id")
    raw_store_id = data.get("store_id") or user.get("store_id")
    note = (data.get("note") or data.get("customer_note") or "").strip()
    raw_qty = data.get("qty_requested")
    if not raw_product_id or not raw_store_id:
        raise ValidationSecurityError("Indica producto y tienda.")

    try:
        if isinstance(raw_store_id, bool) or isinstance(raw_product_id, bool):
            raise ValueError("Identificador inválido.")
        store_id = int(raw_store_id)
        product_id = int(raw_product_id)
    except (TypeError, ValueError) as exc:
        raise ValidationSecurityError("Producto o tienda inválidos.") from exc

    if raw_qty is None or str(raw_qty).strip() == "":
        qty_req = 1
    else:
        if isinstance(raw_qty, bool):
            raise ValidationSecurityError("La cantidad solicitada debe ser un entero mayor a 0.")
        try:
            qty_req = int(raw_qty)
        except (TypeError, ValueError) as exc:
            raise ValidationSecurityError("La cantidad solicitada debe ser un entero mayor a 0.") from exc
    if qty_req <= 0:
        raise ValidationSecurityError("La cantidad solicitada debe ser mayor a 0.")

    authorize_action(conn, user, "stockout_notice", target_store_id=store_id, reason=note)

    prod_row = conn.execute("SELECT id FROM products WHERE id = ?", (product_id,)).fetchone()
    if not prod_row:
        raise ValidationSecurityError("Producto no encontrado.")
    store_row = conn.execute("SELECT id FROM stores WHERE id = ?", (store_id,)).fetchone()
    if not store_row:
        raise ValidationSecurityError("Tienda no encontrada.")

    cur = conn.execute(
        """
        INSERT INTO stockout_notifications (product_id, store_id, qty_requested, customer_note, reported_by, resolved, created_at)
        VALUES (?, ?, ?, ?, ?, 0, ?)
        """,
        (product_id, store_id, qty_req, note, user["username"], now_iso()),
    )
    nid = int(cur.lastrowid)
    record_audit(
        conn,
        user=user,
        entity_type="stockout_notification",
        entity_id=nid,
        product_id=product_id,
        field_name="stockout_notice",
        old_value="",
        new_value=f"tienda:{store_id} qty:{qty_req}",
        reason=note or "Notificación de producto sin stock",
    )
    conn.commit()
    invalidate_caches()
    return json_ok({"ok": True, "id": nid}, user, status=201)


@workflows_bp.route("/api/exchanges/submit", methods=["POST"])
@auth_required("tiendas")
def submit_exchange():
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}

    store_id = data.get("store_id") or user.get("store_id")
    out_pid = data.get("out_product_id")
    in_pid = data.get("in_product_id")
    reason = (data.get("reason") or "").strip()

    if not store_id or not in_pid or not reason:
        raise ValidationSecurityError("Selecciona tienda, producto que entra y motivo.")
    store_id = int(store_id)
    authorize_action(conn, user, "exchange_submit", target_store_id=store_id, reason=reason)

    now = now_iso()
    today = today_iso()
    cur = conn.execute(
        """
        INSERT INTO exchange_requests (store_id, cut_date, status, created_by, reason, created_at, updated_at)
        VALUES (?, ?, 'enviada', ?, ?, ?, ?)
        """,
        (store_id, today, user["username"], reason, now, now),
    )
    req_id = int(cur.lastrowid)

    floor_loc = conn.execute(
        "SELECT id FROM locations WHERE store_id = ? AND location_type = 'store_floor' LIMIT 1", (store_id,)
    ).fetchone()
    wh_loc = conn.execute(
        "SELECT id FROM locations WHERE store_id = ? AND location_type = 'store_warehouse' LIMIT 1", (store_id,)
    ).fetchone()
    cedis_loc = conn.execute("SELECT id FROM locations WHERE location_type = 'cedis' LIMIT 1").fetchone()

    if out_pid:
        conn.execute(
            """
            INSERT INTO exchange_request_lines (request_id, direction, product_id, qty, from_location_id, to_location_id, paired_product_id, reason, line_status)
            VALUES (?, 'sale', ?, 1, ?, ?, ?, ?, 'pendiente')
            """,
            (req_id, int(out_pid), floor_loc["id"] if floor_loc else None, wh_loc["id"] if wh_loc else None, int(in_pid), reason),
        )
    conn.execute(
        """
        INSERT INTO exchange_request_lines (request_id, direction, product_id, qty, from_location_id, to_location_id, paired_product_id, reason, line_status)
        VALUES (?, 'entra', ?, 1, ?, ?, ?, ?, 'pendiente')
        """,
        (req_id, int(in_pid), cedis_loc["id"] if cedis_loc else None, floor_loc["id"] if floor_loc else None, int(out_pid) if out_pid else None, reason),
    )

    record_audit(
        conn,
        user=user,
        entity_type="exchange_request",
        entity_id=req_id,
        product_id=int(in_pid),
        field_name="status",
        old_value="",
        new_value="enviada",
        reason=reason,
    )
    conn.commit()
    invalidate_caches()

    # Conteo de productos en rojo sin exhibir que quedaron sin atender en esta tienda
    pipe = get_cached_pipeline(conn)
    red_pids_store = {
        int(r["id"])
        for r in pipe["panel_rows"]
        if r.get("days_without_display") is not None
        and str(r.get("unexhibited_color") or "").lower() == "rojo"
        and ((r.get("exhibition_status_by_store_id") or {}).get(store_id) or {}).get("allowed")
        and ((r.get("exhibition_status_by_store_id") or {}).get(store_id) or {}).get("state") != "En piso"
    }
    unattended_red = len(red_pids_store - {int(in_pid)})
    return json_ok(
        {
            "ok": True,
            "id": req_id,
            "status": "enviada",
            "unattended_red_unexhibited_count": unattended_red,
        },
        user,
        status=201,
    )


@workflows_bp.route("/api/exchanges/<int:exchange_id>/approve", methods=["POST"])
@auth_required("tiendas")
def approve_exchange(exchange_id: int):
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}

    auth_info = authorize_action(
        conn,
        user,
        "exchange_approve",
        password=data.get("password"),
        reason=data.get("reason"),
    )

    req_row = conn.execute("SELECT * FROM exchange_requests WHERE id = ?", (exchange_id,)).fetchone()
    if not req_row:
        return json_ok({"error": "Solicitud de intercambio no encontrada.", "code": "not_found"}, user, status=404)

    if req_row["status"] != "enviada":
        raise ValidationSecurityError(
            f"La solicitud de intercambio #{exchange_id} ya fue procesada (estatus actual: {req_row['status']})."
        )

    decision = (data.get("decision") or "aprobar").strip().lower()
    if decision not in ("aprobar", "rechazar"):
        raise ValidationSecurityError("Decisión inválida: usa aprobar o rechazar.")

    now = now_iso()
    new_status = "aprobada" if decision == "aprobar" else "rechazada"
    cur_claim = conn.execute(
        """
        UPDATE exchange_requests
        SET status = ?, approved_by = ?, on_behalf_of = ?, updated_at = ?
        WHERE id = ? AND status = 'enviada'
        """,
        (new_status, user["username"], auth_info["on_behalf_of"], now, exchange_id),
    )
    if cur_claim.rowcount != 1:
        conn.rollback()
        raise ValidationSecurityError(
            f"La solicitud de intercambio #{exchange_id} ya fue procesada por otra operación."
        )

    sandbox_doc = None
    if decision == "aprobar":
        lines = [dict(r) for r in conn.execute("SELECT * FROM exchange_request_lines WHERE request_id = ?", (exchange_id,)).fetchall()]
        conn.execute("UPDATE exchange_request_lines SET line_status = 'aprobada' WHERE request_id = ?", (exchange_id,))
        sandbox_doc = get_odoo_adapter().create_internal_transfer(
            conn,
            transfer_kind="intercambio_exhibicion",
            store_id=req_row["store_id"],
            lines=[
                {
                    "direction": l["direction"],
                    "product_id": l["product_id"],
                    "qty": l["qty"],
                    "from_location_id": l["from_location_id"],
                    "to_location_id": l["to_location_id"],
                }
                for l in lines
            ],
            created_by=user["username"],
            on_behalf_of=auth_info["on_behalf_of"],
            execute_balance_move=False,
            request_id=exchange_id,
        )
    else:
        conn.execute("UPDATE exchange_request_lines SET line_status = 'rechazada' WHERE request_id = ?", (exchange_id,))

    record_audit(
        conn,
        user=user,
        entity_type="exchange_request",
        entity_id=exchange_id,
        field_name="status",
        old_value=req_row["status"],
        new_value=new_status,
        reason=auth_info["reason"],
        on_behalf_of=auth_info["on_behalf_of"],
    )
    conn.commit()
    invalidate_caches()

    req_store_id = int(req_row["store_id"])
    pipe = get_cached_pipeline(conn)
    in_pids_req = {
        int(r["product_id"])
        for r in conn.execute(
            "SELECT product_id FROM exchange_request_lines WHERE request_id = ? AND direction = 'entra'",
            (exchange_id,),
        ).fetchall()
    }
    red_pids_store = {
        int(r["id"])
        for r in pipe["panel_rows"]
        if r.get("days_without_display") is not None
        and str(r.get("unexhibited_color") or "").lower() == "rojo"
        and ((r.get("exhibition_status_by_store_id") or {}).get(req_store_id) or {}).get("allowed")
        and ((r.get("exhibition_status_by_store_id") or {}).get(req_store_id) or {}).get("state") != "En piso"
    }
    unattended_red = len(red_pids_store - in_pids_req)
    return json_ok(
        {
            "ok": True,
            "id": exchange_id,
            "status": new_status,
            "sandbox_doc": sandbox_doc,
            "unattended_red_unexhibited_count": unattended_red,
        },
        user,
    )


# ===========================================================================
# 4. ANÁLISIS (11 REPORTES) Y PICOS DE VENTA
# ===========================================================================

@workflows_bp.route("/api/analytics", methods=["GET"])
@auth_required("analisis")
def get_analytics():
    conn = get_db()
    user = g.current_user
    report_key = (request.args.get("report") or "").strip()

    def _build():
        pipe = get_cached_pipeline(conn)
        analytics = pipe["analytics"]
        if report_key and report_key in (analytics.get("reports") or {}):
            rep = analytics["reports"][report_key]
            return {
                "as_of": analytics.get("as_of"),
                "monthly_summary": analytics.get("monthly_summary"),
                "report": rep,
                "reports": {report_key: rep},
            }
        return analytics

    return cached_json_ok(f"analytics:{report_key}", _build, user, conn=conn)


@workflows_bp.route("/api/peaks", methods=["GET"])
@auth_required("analisis")
def list_peaks():
    conn = get_db()
    user = g.current_user

    def _build():
        rows = conn.execute(
            """
            SELECT pk.*, p.sku, p.name AS product_name
            FROM sales_peaks pk
            LEFT JOIN products p ON p.id = pk.product_id
            ORDER BY CASE WHEN pk.classification = 'Sin clasificar' THEN 0 ELSE 1 END, pk.period_ym DESC, pk.id DESC
            """
        ).fetchall()

        reason_labels = {
            "folio_monto": "Folio ≥ $1,000,000 sin IVA",
            "folio_piezas": "Partida con volumen atípico de piezas",
            "mes_atipico": "Mes > 2.5× promedio de 6 meses",
        }
        peaks = []
        for r in rows:
            d = dict(r)
            peaks.append(
                {
                    **d,
                    "period": d["period_ym"],
                    "month": d["period_ym"],
                    "order_ref": d["folio"],
                    "units": d["magnitude_units"],
                    "magnitude": d["magnitude_units"],
                    "amount": d["magnitude_amount"],
                    "detection_reason": reason_labels.get(d["detection_type"], d["detection_type"]),
                }
            )
        return {"peaks": peaks}

    return cached_json_ok("peaks", _build, user, conn=conn)


PEAK_CLASS_MAP = {
    "proyecto": "Proyecto",
    "promocion": "Promoción",
    "promoción": "Promoción",
    "tendencia": "Tendencia",
    "demanda_normal": "Tendencia",
    "atipico": "Atípico",
    "atípico": "Atípico",
}


@workflows_bp.route("/api/peaks/<int:peak_id>/classify", methods=["POST"])
@auth_required("analisis")
def classify_peak(peak_id: int):
    conn = get_db()
    user = g.current_user
    data = request.get_json(silent=True) or {}

    auth_info = authorize_field_edit(
        conn,
        user,
        "peak_classification",
        password=data.get("password"),
        reason=data.get("reason"),
    )

    raw_cls = (data.get("classification") or "").strip().lower()
    canonical_cls = PEAK_CLASS_MAP.get(raw_cls)
    if not canonical_cls:
        raise ValidationSecurityError(
            "Clasificación inválida: usa Proyecto, Promoción, Tendencia o Atípico."
        )

    peak = conn.execute("SELECT * FROM sales_peaks WHERE id = ?", (peak_id,)).fetchone()
    if not peak:
        return json_ok({"error": "Pico de venta no encontrado.", "code": "not_found"}, user, status=404)

    conn.execute(
        """
        UPDATE sales_peaks
        SET classification = ?, classified_by = ?, classified_at = ?, notes = ?
        WHERE id = ?
        """,
        (canonical_cls, user["username"], now_iso(), auth_info["reason"], peak_id),
    )
    record_audit(
        conn,
        user=user,
        entity_type="sales_peak",
        entity_id=peak_id,
        product_id=peak["product_id"],
        field_name="peak_classification",
        old_value=peak["classification"],
        new_value=canonical_cls,
        reason=auth_info["reason"],
        on_behalf_of=auth_info["on_behalf_of"],
    )
    conn.commit()
    trigger_recompute(conn)
    return json_ok({"ok": True, "id": peak_id, "classification": canonical_cls}, user)
