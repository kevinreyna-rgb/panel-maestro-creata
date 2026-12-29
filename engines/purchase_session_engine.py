"""Motor de Sesión de Compra por Categoría, Canasta de Importación, Fusión y Aprendizaje.

Implementa el Complemento al Panel Maestro de Resurtido:
- Sesiones semanales por categoría con día de revisión y responsable configurables.
- Selección explícita de líneas (ninguna línea llega preseleccionada; Criterio a).
- Anti-duplicidad a nivel SQL + validación contra OC en borrador / en aprobación (Criterio b).
- Barra de totales en vivo con presupuesto de categoría, comprometido, seleccionado, saldo,
  desglose por proveedor, condición de pago, impacto en flujo y tope duro con override de
  Dirección registrado en bitácora (Criterio c).
- Previsualización agrupada por proveedor, devolución con comentario, y fusión en OC en
  borrador existente dentro de la ventana de corte del proveedor (Criterio d).
- Bitácora inalterable por acción individual y masiva (Criterio e).
- Canasta de importación multi-sesión/multi-categoría para proveedores importados
  (Hangkai, G&C, ADS) que acumula CBM y pagos y solo se envía al cerrar (Criterio f).
- Tablero "Pendientes de decisión" para líneas rojas sin decisión al cierre y aprendizaje
  histórico por sesión/categoría/proveedor para calibrar la columna "Por qué".
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple

from db import now_iso, rows_to_dicts, today_iso
from engines import ParamResolver, get_as_of_date, load_param_resolver, parse_date
from security import (
    SecurityError,
    ValidationSecurityError,
    authorize_action,
    record_audit,
    record_bulk_audit,
)

WEEKDAY_NAMES_ES = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
_WEEKDAY_NORM = {
    "lunes": "lunes",
    "martes": "martes",
    "miercoles": "miércoles",
    "miércoles": "miércoles",
    "jueves": "jueves",
    "viernes": "viernes",
    "sabado": "sábado",
    "sábado": "sábado",
    "domingo": "domingo",
}

ACTIVE_LOCK_STATES = ("seleccionado", "en_previsualizacion", "aprobado", "oc_borrador")
PURCHASED_STATES = ("en_previsualizacion", "aprobado", "oc_borrador", "oc_confirmada")


def normalize_weekday(raw: Optional[str]) -> str:
    txt = str(raw or "").strip().lower()
    return _WEEKDAY_NORM.get(txt, txt or "lunes")


def get_today_weekday_es(as_of: Optional[date] = None) -> str:
    dt = as_of or parse_date(today_iso()) or date.today()
    return WEEKDAY_NAMES_ES[dt.weekday()]


def _get_discard_reasons(params: ParamResolver) -> List[str]:
    raw = params("purchase_discard_reasons")
    if isinstance(raw, list) and raw:
        return [str(x).strip() for x in raw if str(x).strip()]
    return ["ya viene en camino", "esperar", "descontinuar", "negociar", "otro"]


def _get_purchase_iva_rate(params: ParamResolver, category: Optional[str] = None, supplier: Optional[str] = None) -> float:
    val = params("purchase_iva_rate", category=category, supplier=supplier)
    if val is None:
        return 0.16
    return max(0.0, float(val))


def _is_import_supplier(sup: Optional[Dict[str, Any]]) -> bool:
    if not sup:
        return False
    return str(sup.get("origin") or "").strip().lower() == "importado"


def _extract_semaphore_overall(row: Optional[Dict[str, Any]], default: str = "") -> str:
    if not row:
        return default
    sem = row.get("semaphore")
    if isinstance(sem, dict) and sem.get("color"):
        return str(sem["color"]).strip().lower()
    if row.get("semaphore_overall"):
        return str(row["semaphore_overall"]).strip().lower()
    return default


def _extract_semaphore_availability(row: Optional[Dict[str, Any]], default: str = "") -> str:
    if not row:
        return default
    ind = row.get("indicators")
    if isinstance(ind, dict):
        disp = ind.get("disponibilidad")
        if isinstance(disp, dict) and disp.get("color"):
            return str(disp["color"]).strip().lower()
    if row.get("semaphore_availability"):
        return str(row["semaphore_availability"]).strip().lower()
    return default


def _compute_supplier_cashflow(
    sup: Dict[str, Any],
    *,
    subtotal_no_iva: float,
    freight_amount: float,
    max_prod_days: int,
    as_of: date,
    params: ParamResolver,
) -> Dict[str, Any]:
    """Calcula condición de pago legible e hitos de flujo de efectivo leyendo `suppliers`."""
    origin = str(sup.get("origin") or "nacional").strip().lower()
    adv_pct = float(sup.get("payment_advance_pct") or 0.0)
    deliv_pct = float(sup.get("payment_delivery_pct") or 0.0)
    cred_pct = float(sup.get("payment_credit_pct") or 0.0)
    cred_days = int(sup.get("credit_days") or 0)
    trigger = str(sup.get("payment_trigger_event") or "recepcion").strip().lower()
    event_lbl = str(sup.get("credit_event_label") or "").strip()

    if adv_pct == 0 and deliv_pct == 0 and cred_pct == 0:
        if origin == "importado":
            adv_pct, cred_pct, cred_days, trigger = 30.0, 70.0, 60, "produccion_terminada"
        else:
            deliv_pct, trigger = 100.0, "recepcion"

    freight_days = sup.get("freight_days")
    if freight_days is None:
        freight_days = int(
            params("default_freight_days_importado" if origin == "importado" else "default_freight_days_nacional")
            or (45 if origin == "importado" else 10)
        )
    else:
        freight_days = int(freight_days)

    prod_days = max(1, int(max_prod_days or sup.get("production_days_backup") or 30))
    prod_end_dt = as_of + timedelta(days=prod_days)
    arrival_dt = prod_end_dt + timedelta(days=freight_days)

    parts: List[str] = []
    if adv_pct > 0:
        parts.append(f"Anticipo {int(round(adv_pct))}%")
    if deliv_pct > 0:
        parts.append(f"Contra entrega {int(round(deliv_pct))}%")
    if cred_pct > 0:
        parts.append(f"Crédito {cred_days}d ({int(round(cred_pct))}%)")
    if not parts:
        parts.append("Sin condición certificada")
    terms_label = " · ".join(parts)

    events: List[Dict[str, Any]] = []
    if adv_pct > 0 and subtotal_no_iva > 0:
        events.append(
            {
                "kind": "anticipo",
                "label": f"Anticipo ({int(round(adv_pct))}%)",
                "pct": adv_pct,
                "date": as_of.isoformat(),
                "amount": round(subtotal_no_iva * (adv_pct / 100.0), 2),
            }
        )
    if deliv_pct > 0 and subtotal_no_iva > 0:
        if trigger == "produccion_terminada" or "producción" in event_lbl.lower():
            d_dt = prod_end_dt + timedelta(days=cred_days if cred_days > 0 else 60)
            lbl = f"Saldo post-producción ({int(round(deliv_pct))}%)"
        elif trigger == "embarque" or "fletera" in event_lbl.lower():
            d_dt = prod_end_dt
            lbl = f"Contra embarque ({int(round(deliv_pct))}%)"
        else:
            d_dt = arrival_dt
            lbl = f"Contra recepción ({int(round(deliv_pct))}%)"
        events.append(
            {
                "kind": "liquidacion",
                "label": lbl,
                "pct": deliv_pct,
                "date": d_dt.isoformat(),
                "amount": round(subtotal_no_iva * (deliv_pct / 100.0), 2),
            }
        )
    if cred_pct > 0 and subtotal_no_iva > 0:
        if trigger in ("orden", "factura"):
            base_dt = as_of
        elif trigger in ("embarque", "produccion_terminada") or "producción" in event_lbl.lower():
            base_dt = prod_end_dt
        else:
            base_dt = arrival_dt
        c_dt = base_dt + timedelta(days=cred_days)
        events.append(
            {
                "kind": "credito",
                "label": f"Saldo crédito {cred_days}d ({int(round(cred_pct))}%)",
                "pct": cred_pct,
                "date": c_dt.isoformat(),
                "amount": round(subtotal_no_iva * (cred_pct / 100.0), 2),
            }
        )
    if freight_amount > 0:
        events.append(
            {
                "kind": "flete",
                "label": "Gastos de importación / traída" if origin == "importado" else "Flete nacional",
                "pct": float(sup.get("freight_pct") or (55.0 if origin == "importado" else 13.0)),
                "date": arrival_dt.isoformat(),
                "amount": round(freight_amount, 2),
            }
        )

    return {
        "terms_label": terms_label,
        "advance_pct": adv_pct,
        "delivery_pct": deliv_pct,
        "credit_pct": cred_pct,
        "credit_days": cred_days,
        "trigger_event": trigger,
        "production_end_est": prod_end_dt.isoformat(),
        "arrival_est": arrival_dt.isoformat(),
        "events": events,
        "immediate_outflow": round(sum(e["amount"] for e in events if e["kind"] == "anticipo"), 2),
        "deferred_outflow": round(sum(e["amount"] for e in events if e["kind"] != "anticipo"), 2),
    }


def _compute_line_warnings(
    *,
    qty: float,
    suggested_qty: float,
    available_today: float,
    incoming_qty: float,
    monthly_demand: float,
    min_order_qty: int,
    order_multiple: int,
    params: ParamResolver,
    category: str,
) -> Dict[str, Any]:
    """Calcula advertencias vivas por línea: tolerancia sobre sugerido, sobrestock >4m, mínimos/múltiplos."""
    tol_pct = float(params("purchase_qty_tolerance_pct", category=category) or 25.0)
    max_cov_m = float(params("purchase_max_coverage_months", category=category) or 4.0)

    tol_warn = False
    tol_msg = ""
    if qty > 0 and suggested_qty > 0:
        pct_over = ((qty - suggested_qty) / suggested_qty) * 100.0
        if pct_over > tol_pct:
            tol_warn = True
            tol_msg = f"Supera el sugerido en {pct_over:.0f}% (tolerancia {tol_pct:.0f}%)"
    elif qty > 0 and suggested_qty <= 0:
        tol_warn = True
        tol_msg = "Cantidad capturada sin sugerido del sistema"

    proj_cov_m: Optional[float] = None
    overstock_warn = False
    overstock_msg = ""
    if qty > 0:
        total_after = float(available_today or 0.0) + float(incoming_qty or 0.0) + float(qty)
        if monthly_demand and monthly_demand > 0:
            proj_cov_m = round(total_after / float(monthly_demand), 2)
            if proj_cov_m > max_cov_m:
                overstock_warn = True
                overstock_msg = f"Cobertura proyectada de {proj_cov_m:.1f} meses (umbral {max_cov_m:.1f} meses)"
        else:
            overstock_warn = True
            overstock_msg = "Sin demanda mensual registrada (riesgo de sobrestock)"

    min_q = max(1, int(min_order_qty or 1))
    mult_q = max(1, int(order_multiple or 1))
    mm_warn = False
    mm_msg = ""
    if qty > 0:
        issues = []
        if qty < min_q:
            issues.append(f"menor al mínimo ({min_q})")
        if mult_q > 1 and (int(round(qty)) % mult_q) != 0:
            issues.append(f"no es múltiplo de {mult_q}")
        if issues:
            mm_warn = True
            mm_msg = " · ".join(issues)

    return {
        "tolerance_warning": tol_warn,
        "tolerance_message": tol_msg,
        "overstock_warning": overstock_warn,
        "overstock_message": overstock_msg,
        "projected_coverage_months": proj_cov_m,
        "min_multiple_warning": mm_warn,
        "min_multiple_message": mm_msg,
    }


def get_learning_calibration_map(conn: sqlite3.Connection) -> Dict[Tuple[str, Optional[int]], Dict[str, Any]]:
    """Agrega histórico de sesiones cerradas por (categoría, proveedor) para calibrar 'Por qué'."""
    rows = conn.execute(
        """
        SELECT category, supplier_id, supplier_name,
               COUNT(*) AS sessions_count,
               SUM(suggested_lines_count) AS sug_total,
               SUM(accepted_lines_count) AS acc_total,
               SUM(modified_qty_lines_count) AS mod_total,
               SUM(postponed_lines_count) AS pos_total,
               SUM(discarded_lines_count) AS des_total,
               GROUP_CONCAT(discard_reasons_json, '|||') AS reasons_concat
        FROM purchase_session_learning
        GROUP BY category, supplier_id
        """
    ).fetchall()
    out: Dict[Tuple[str, Optional[int]], Dict[str, Any]] = {}
    for r in rows:
        sug = int(r["sug_total"] or 0)
        acc = int(r["acc_total"] or 0)
        mod = int(r["mod_total"] or 0)
        reasons_agg: Dict[str, int] = defaultdict(int)
        for chunk in str(r["reasons_concat"] or "").split("|||"):
            chunk = chunk.strip()
            if not chunk:
                continue
            try:
                d = json.loads(chunk)
                if isinstance(d, dict):
                    for k, v in d.items():
                        reasons_agg[str(k)] += int(v or 0)
            except Exception:
                pass
        acc_pct = round((acc / sug) * 100.0, 1) if sug > 0 else 0.0
        mod_pct = round((mod / acc) * 100.0, 1) if acc > 0 else 0.0
        top_reason = max(reasons_agg.items(), key=lambda kv: kv[1])[0] if reasons_agg else ""
        note = f"Histórico ({r['sessions_count']} ses.): {acc_pct:.0f}% aceptados, {mod_pct:.0f}% cant. ajustada"
        if top_reason:
            note += f", principal descarte: {top_reason}"
        out[(r["category"], r["supplier_id"])] = {
            "category": r["category"],
            "supplier_id": r["supplier_id"],
            "supplier_name": r["supplier_name"] or "",
            "sessions_count": int(r["sessions_count"] or 0),
            "suggested_total": sug,
            "accepted_total": acc,
            "modified_total": mod,
            "postponed_total": int(r["pos_total"] or 0),
            "discarded_total": int(r["des_total"] or 0),
            "accepted_pct": acc_pct,
            "modified_pct": mod_pct,
            "discard_reasons": dict(reasons_agg),
            "top_discard_reason": top_reason,
            "calibration_note": note,
        }
    return out


EXCLUDED_SESSION_CATEGORIES = frozenset(
    {"telas", "tela", "servicios", "ingreso financiero", "descontinuado"}
)


def _is_excluded_session_category(category: Any) -> bool:
    return str(category or "").strip().lower() in EXCLUDED_SESSION_CATEGORIES


def get_category_schedule(conn: sqlite3.Connection, panel_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Devuelve calendario configurable de revisión por categoría y cuál corresponde al día actual."""
    params = load_param_resolver(conn)
    today_dt = get_as_of_date(conn)
    today_wd = get_today_weekday_es(today_dt)

    categories = sorted(
        {
            str(r.get("category") or "").strip()
            for r in panel_rows
            if str(r.get("category") or "").strip()
            and not _is_excluded_session_category(r.get("category"))
        }
    )
    open_sessions = {
        r["category"]: dict(r)
        for r in conn.execute(
            "SELECT * FROM purchase_sessions WHERE kind = 'semanal' AND status = 'abierta'"
        ).fetchall()
    }
    pending_red_by_cat = {
        r["category"]: int(r["cnt"] or 0)
        for r in conn.execute(
            """
            SELECT psl.category, COUNT(*) AS cnt
            FROM purchase_session_lines psl
            JOIN purchase_sessions ps ON ps.id = psl.session_id
            WHERE ps.kind = 'semanal' AND ps.status = 'cerrada'
              AND psl.is_red_line = 1 AND psl.state = 'sugerido'
              AND psl.pending_resolved_at IS NULL
            GROUP BY psl.category
            """
        ).fetchall()
    }
    suggested_by_cat: Dict[str, int] = defaultdict(int)
    for r in panel_rows:
        cat = str(r.get("category") or "").strip()
        if cat and float(r.get("suggested_order_qty") or 0) > 0:
            suggested_by_cat[cat] += 1

    schedule: List[Dict[str, Any]] = []
    today_categories: List[str] = []
    for cat in categories:
        wd = normalize_weekday(params("purchase_review_weekday", category=cat))
        resp = str(params("purchase_review_responsible", category=cat) or "").strip()
        is_today = wd == today_wd
        if is_today:
            today_categories.append(cat)
        osess = open_sessions.get(cat)
        schedule.append(
            {
                "category": cat,
                "review_weekday": wd,
                "responsible": resp,
                "is_today": is_today,
                "suggested_count": int(suggested_by_cat.get(cat, 0)),
                "open_session_id": int(osess["id"]) if osess else None,
                "open_session_opened_by": osess["opened_by"] if osess else None,
                "pending_red_count": int(pending_red_by_cat.get(cat, 0)),
            }
        )

    default_category = (
        today_categories[0]
        if today_categories
        else (
            max(schedule, key=lambda x: (x["open_session_id"] is not None, x["suggested_count"]))["category"]
            if schedule
            else ""
        )
    )
    return {
        "today": today_dt.isoformat(),
        "today_weekday": today_wd,
        "today_categories": today_categories,
        "default_category": default_category,
        "categories": schedule,
        "discard_reasons": _get_discard_reasons(params),
    }


def _find_draft_po_product_locks(conn: sqlite3.Connection) -> Dict[int, Dict[str, Any]]:
    """Productos que ya tienen una OC en borrador (`status='draft'`) en `purchase_orders`."""
    rows = conn.execute(
        """
        SELECT pol.product_id, po.id AS po_id, po.po_number, po.odoo_rfq_ref,
               po.supplier_id, po.category, po.order_date,
               SUM(MAX(0, pol.qty_ordered - pol.qty_received)) AS qty_pending
        FROM purchase_order_lines pol
        JOIN purchase_orders po ON po.id = pol.po_id
        WHERE po.status = 'draft' AND pol.line_status IN ('open', 'partial')
        GROUP BY pol.product_id
        """
    ).fetchall()
    return {int(r["product_id"]): dict(r) for r in rows}


def _find_active_session_locks(conn: sqlite3.Connection, *, exclude_session_id: Optional[int] = None) -> Dict[int, Dict[str, Any]]:
    """Productos activos en otra sesión, propuesta en aprobación, canasta de importación u OC borrador."""
    sql = """
        SELECT psl.id AS line_id, psl.session_id, psl.product_id, psl.state, psl.qty,
               psl.po_id, psl.odoo_ref, ps.kind, ps.category, ps.supplier_id,
               s.name AS supplier_name
        FROM purchase_session_lines psl
        JOIN purchase_sessions ps ON ps.id = psl.session_id
        LEFT JOIN suppliers s ON s.id = psl.supplier_id
        WHERE psl.state IN ('seleccionado', 'en_previsualizacion', 'aprobado', 'oc_borrador')
    """
    params_sql: List[Any] = []
    if exclude_session_id is not None:
        sql += " AND psl.session_id <> ?"
        params_sql.append(int(exclude_session_id))
    rows = conn.execute(sql, params_sql).fetchall()
    return {int(r["product_id"]): dict(r) for r in rows}


def _find_active_proposal_product_locks(conn: sqlite3.Connection) -> Dict[int, Dict[str, Any]]:
    """Productos en propuestas enviadas (pendientes de decisión de Dirección)."""
    rows = conn.execute(
        """
        SELECT opl.product_id, op.id AS proposal_id, op.category, op.session_id, opl.requested_qty
        FROM order_proposal_lines opl
        JOIN order_proposals op ON op.id = opl.proposal_id
        WHERE op.status = 'enviado' AND opl.line_status = 'pendiente'
        """
    ).fetchall()
    return {int(r["product_id"]): dict(r) for r in rows}


def find_mergeable_draft_pos(
    conn: sqlite3.Connection,
    supplier_ids: Iterable[int],
    *,
    current_category: str = "",
    as_of: Optional[date] = None,
    params: Optional[ParamResolver] = None,
) -> Dict[int, Dict[str, Any]]:
    """Encuentra OC en borrador abiertas por proveedor dentro de su ventana de corte (Criterio d)."""
    sids = sorted({int(s) for s in supplier_ids if s is not None})
    if not sids:
        return {}
    params = params or load_param_resolver(conn)
    as_of = as_of or get_as_of_date(conn)
    sup_names = {
        int(r["id"]): r["name"]
        for r in conn.execute(
            f"SELECT id, name FROM suppliers WHERE id IN ({','.join('?' for _ in sids)})",
            sids,
        ).fetchall()
    }
    rows = conn.execute(
        f"""
        SELECT po.*, COUNT(pol.id) AS lines_count,
               COALESCE(SUM(pol.qty_ordered * pol.unit_cost), 0.0) AS subtotal_no_iva
        FROM purchase_orders po
        LEFT JOIN purchase_order_lines pol ON pol.po_id = po.id AND pol.line_status IN ('open', 'partial')
        WHERE po.status = 'draft' AND po.supplier_id IN ({','.join('?' for _ in sids)})
        GROUP BY po.id
        ORDER BY po.id DESC
        """,
        sids,
    ).fetchall()
    out: Dict[int, Dict[str, Any]] = {}
    for r in rows:
        sid = int(r["supplier_id"])
        if sid in out:
            continue
        sup_name = sup_names.get(sid, "")
        win_days = int(params("supplier_po_merge_window_days", supplier=sup_name) or 7)
        order_dt = parse_date(r["order_date"]) or as_of
        cut_until = parse_date(r["cut_window_until"]) or (order_dt + timedelta(days=win_days))
        if as_of > cut_until:
            continue
        po_cats = [c.strip() for c in str(r["category"] or "").split(",") if c.strip()]
        out[sid] = {
            "po_id": int(r["id"]),
            "po_number": r["po_number"],
            "odoo_rfq_ref": r["odoo_rfq_ref"] or r["po_number"],
            "supplier_id": sid,
            "supplier_name": sup_name,
            "order_date": r["order_date"],
            "cut_window_until": cut_until.isoformat(),
            "categories": po_cats,
            "is_other_category": bool(current_category and (not po_cats or current_category not in po_cats)),
            "lines_count": int(r["lines_count"] or 0),
            "subtotal_no_iva": round(float(r["subtotal_no_iva"] or 0.0), 2),
        }
    return out


def _ensure_open_import_basket(
    conn: sqlite3.Connection,
    supplier_id: int,
    user: Dict[str, Any],
) -> Dict[str, Any]:
    """Obtiene o crea la canasta de importación abierta para un proveedor importado."""
    existing = conn.execute(
        """
        SELECT * FROM purchase_sessions
        WHERE kind = 'canasta_importacion' AND supplier_id = ? AND status = 'abierta'
        LIMIT 1
        """,
        (int(supplier_id),),
    ).fetchone()
    if existing:
        return dict(existing)

    now = now_iso()
    today = today_iso()
    cur = conn.execute(
        """
        INSERT INTO purchase_sessions (
            kind, category, supplier_id, status, scheduled_date,
            responsible_user_id, responsible_name, opened_by, opened_at, version
        ) VALUES ('canasta_importacion', NULL, ?, 'abierta', ?, ?, ?, ?, ?, 1)
        """,
        (
            int(supplier_id),
            today,
            user.get("id"),
            user.get("full_name") or user.get("username") or "",
            user["username"],
            now,
        ),
    )
    basket_id = int(cur.lastrowid)
    record_audit(
        conn,
        user=user,
        entity_type="purchase_session",
        entity_id=basket_id,
        field_name="import_basket_open",
        old_value=None,
        new_value=f"supplier_id={supplier_id}",
        reason="Apertura automática de canasta de importación por proveedor",
    )
    return dict(conn.execute("SELECT * FROM purchase_sessions WHERE id = ?", (basket_id,)).fetchone())


def open_or_get_session(
    conn: sqlite3.Connection,
    *,
    category: str,
    panel_rows: List[Dict[str, Any]],
    user: Dict[str, Any],
    force_new: bool = False,
) -> Dict[str, Any]:
    """Abre (o retoma si ya está abierta) la sesión semanal de compra para una categoría.

    Regla central: ninguna línea llega preseleccionada (`state = 'sugerido'` o `'ya_cubierto'`).
    """
    cat = str(category or "").strip()
    if not cat:
        raise ValidationSecurityError("Debes indicar una categoría para abrir la sesión de compra.")
    if _is_excluded_session_category(cat):
        raise ValidationSecurityError(
            f"La categoría '{cat}' está excluida de sesiones de compra independientes (las telas se consultan dentro de cada producto)."
        )

    existing = conn.execute(
        """
        SELECT * FROM purchase_sessions
        WHERE kind = 'semanal' AND category = ? AND status = 'abierta'
        ORDER BY id DESC LIMIT 1
        """,
        (cat,),
    ).fetchone()
    if existing and not force_new:
        return get_session_detail(conn, int(existing["id"]), panel_rows=panel_rows)
    if existing and force_new:
        raise SecurityError(
            f"Ya existe una sesión abierta (#{existing['id']}) para la categoría {cat}. Ciérrala antes de abrir otra.",
            status_code=409,
            code="session_already_open",
        )

    params = load_param_resolver(conn)
    today = today_iso()
    now = now_iso()
    min_cov_m = float(params("purchase_min_coverage_months", category=cat) or 1.5)
    iva_rate = _get_purchase_iva_rate(params, category=cat)
    resp_name = str(params("purchase_review_responsible", category=cat) or "").strip() or (
        user.get("full_name") or user.get("username") or ""
    )

    resp_user = conn.execute(
        "SELECT id, full_name FROM users WHERE LOWER(username) = LOWER(?) OR LOWER(full_name) = LOWER(?) LIMIT 1",
        (resp_name, resp_name),
    ).fetchone()

    cur = conn.execute(
        """
        INSERT INTO purchase_sessions (
            kind, category, supplier_id, status, scheduled_date,
            responsible_user_id, responsible_name, opened_by, opened_at, version
        ) VALUES ('semanal', ?, NULL, 'abierta', ?, ?, ?, ?, ?, 1)
        """,
        (
            cat,
            today,
            int(resp_user["id"]) if resp_user else user.get("id"),
            resp_user["full_name"] if resp_user else resp_name,
            user["username"],
            now,
        ),
    )
    session_id = int(cur.lastrowid)

    # Reactivar líneas pospuestas de sesiones anteriores cuya fecha de revisión ya venció
    due_postponed = {
        int(r["product_id"]): dict(r)
        for r in conn.execute(
            """
            SELECT psl.id, psl.product_id, psl.review_date, psl.reason_text
            FROM purchase_session_lines psl
            JOIN purchase_sessions ps ON ps.id = psl.session_id
            WHERE ps.kind = 'semanal' AND psl.category = ?
              AND psl.state = 'pospuesto'
              AND psl.review_date IS NOT NULL AND psl.review_date <= ?
            ORDER BY psl.id DESC
            """,
            (cat, today),
        ).fetchall()
    }

    draft_locks = _find_draft_po_product_locks(conn)
    active_locks = _find_active_session_locks(conn, exclude_session_id=session_id)
    prop_locks = _find_active_proposal_product_locks(conn)

    cat_rows = [r for r in panel_rows if str(r.get("category") or "").strip() == cat]
    insert_batch: List[Tuple[Any, ...]] = []
    for r in cat_rows:
        pid = int(r["id"])
        sup_id = int(r.get("supplier_id") or 0)
        if sup_id <= 0:
            continue
        sug_qty = max(0.0, float(r.get("suggested_order_qty") or 0.0))
        incoming_qty = float(r.get("incoming_qty") or 0.0)
        cov_m = r.get("coverage_months")
        is_top = bool(r.get("is_top"))
        avail = float(r.get("available_today") or 0.0)
        sem_avail = _extract_semaphore_availability(r)
        is_top_stockout = bool(is_top and (avail <= 0 or sem_avail == "rojo"))
        is_low_cov = bool(sug_qty > 0 and cov_m is not None and float(cov_m) < min_cov_m)
        is_red = 1 if (is_top_stockout or is_low_cov) else 0

        unit_no_iva = round(float(r.get("supplier_cost") or 0.0), 2)
        unit_with_iva = round(unit_no_iva * (1.0 + iva_rate), 2)
        landed_u = round(float(r.get("landed_cost") or unit_no_iva), 2)
        cbm_u = round(float(r.get("cbm") or 0.0), 4)

        # Estado inicial: NUNCA preseleccionado
        line_state = "sugerido"
        reason_code = ""
        reason_text = ""
        if pid in active_locks and active_locks[pid].get("kind") == "canasta_importacion":
            line_state = "ya_cubierto"
            reason_code = "en_canasta_importacion"
            reason_text = f"En canasta de importación ({active_locks[pid].get('supplier_name') or ''})"
        elif pid in draft_locks:
            line_state = "ya_cubierto"
            reason_code = "oc_borrador_existente"
            reason_text = f"Ya existe OC en borrador {draft_locks[pid]['po_number']}"
        elif pid in prop_locks:
            line_state = "ya_cubierto"
            reason_code = "en_aprobacion"
            reason_text = f"En previsualización (Propuesta #{prop_locks[pid]['proposal_id']})"
        elif sug_qty <= 0 and incoming_qty > 0:
            line_state = "ya_cubierto"
            reason_code = "mercancia_en_camino"
            reason_text = f"{int(round(incoming_qty))} pzas en camino"
        elif pid in due_postponed:
            reason_text = f"Retomado de pospuesto ({due_postponed[pid]['review_date']})"

        insert_batch.append(
            (
                session_id,
                pid,
                sup_id,
                cat,
                str(r.get("subcategory") or r.get("top_subcategory") or ""),
                sug_qty,
                sug_qty,
                0,
                line_state,
                reason_code,
                reason_text,
                unit_no_iva,
                unit_with_iva,
                landed_u,
                cbm_u,
                is_red,
                1 if is_top_stockout else 0,
                user["username"],
                now,
            )
        )

    if insert_batch:
        conn.executemany(
            """
            INSERT INTO purchase_session_lines (
                session_id, product_id, supplier_id, category, subcategory,
                suggested_qty_snapshot, qty, qty_edited, state, reason_code, reason_text,
                unit_cost_no_iva, unit_cost_with_iva, landed_unit_cost, cbm_unit,
                is_red_line, is_top_stockout, updated_by, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            insert_batch,
        )

    # Marcar como resueltos los pospuestos que ya re-ingresaron
    if due_postponed:
        conn.executemany(
            "UPDATE purchase_session_lines SET pending_resolved_at = ?, pending_resolved_by = ? WHERE id = ?",
            [(now, user["username"], d["id"]) for d in due_postponed.values()],
        )

    record_audit(
        conn,
        user=user,
        entity_type="purchase_session",
        entity_id=session_id,
        field_name="session_open",
        old_value=None,
        new_value=f"{cat} ({len(insert_batch)} líneas)",
        reason=f"Apertura de sesión de compra para {cat}",
    )
    return get_session_detail(conn, session_id, panel_rows=panel_rows)


def compute_session_totals(
    conn: sqlite3.Connection,
    session_id: int,
    *,
    budgets_by_cat: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Calcula la barra fija de totales en vivo y flujo por proveedor sin recomputar el pipeline."""
    sess = conn.execute("SELECT * FROM purchase_sessions WHERE id = ?", (int(session_id),)).fetchone()
    if not sess:
        raise SecurityError(f"Sesión #{session_id} no encontrada.", status_code=404, code="not_found")
    sess_d = dict(sess)
    params = load_param_resolver(conn)
    as_of = get_as_of_date(conn)

    # Cargar presupuesto de categoría desde caché
    cat = sess_d.get("category") or ""
    cat_budget = (budgets_by_cat or {}).get(cat)
    if cat_budget is None and cat:
        row_bc = conn.execute("SELECT data_json FROM budget_cache WHERE category = ?", (cat,)).fetchone()
        if row_bc:
            try:
                cat_budget = json.loads(row_bc["data_json"])
            except Exception:
                cat_budget = {}
    cat_budget = cat_budget or {}
    gross_cap = float(cat_budget.get("gross_cap") or 0.0)
    committed_po = float(cat_budget.get("committed") or (cat_budget.get("steps") or {}).get("C") or 0.0)

    # Sumar TODAS las propuestas activas ('enviado') de la categoría (incluyendo lotes previos de esta misma sesión — Claude C1)
    other_pending_row = conn.execute(
        """
        SELECT COALESCE(SUM(opl.requested_qty * opl.landed_unit_cost), 0.0) AS pending_cost
        FROM order_proposal_lines opl
        JOIN order_proposals op ON op.id = opl.proposal_id
        JOIN products p ON p.id = opl.product_id
        WHERE op.status = 'enviado' AND opl.line_status = 'pendiente'
          AND p.category = ?
        """,
        (cat,),
    ).fetchone()
    other_pending = float(other_pending_row["pending_cost"] or 0.0) if (other_pending_row and cat) else 0.0

    # Incluir también piezas acumuladas en canastas de importación abiertas para esta categoría (Brecha 1.2)
    basket_pending_row = conn.execute(
        """
        SELECT COALESCE(SUM(psl.qty * psl.landed_unit_cost), 0.0) AS basket_cost
        FROM purchase_session_lines psl
        JOIN purchase_sessions ps ON ps.id = psl.session_id
        WHERE ps.kind = 'canasta_importacion' AND ps.status = 'abierta'
          AND psl.state = 'seleccionado'
          AND COALESCE(NULLIF(psl.source_category, ''), psl.category) = ?
        """,
        (cat,),
    ).fetchone()
    import_basket_pending = float(basket_pending_row["basket_cost"] or 0.0) if (basket_pending_row and cat and sess_d["kind"] == "semanal") else 0.0
    committed_total = round(committed_po + other_pending + import_basket_pending, 2)

    lines_rows = conn.execute(
        """
        SELECT psl.*, p.sku, p.name AS product_name, p.min_order_qty, p.order_multiple,
               p.production_days,
               s.name AS supplier_name, s.origin AS supplier_origin, s.freight_pct,
               s.freight_days, s.payment_advance_pct, s.payment_delivery_pct,
               s.payment_credit_pct, s.credit_days, s.payment_trigger_event,
               s.credit_event_label, s.production_days_backup, s.container_cbm_capacity
        FROM purchase_session_lines psl
        JOIN products p ON p.id = psl.product_id
        JOIN suppliers s ON s.id = psl.supplier_id
        WHERE psl.session_id = ?
        """,
        (int(session_id),),
    ).fetchall()

    counts_by_state: Dict[str, int] = defaultdict(int)
    selected_no_iva = 0.0
    selected_with_iva = 0.0
    selected_landed = 0.0
    selected_units = 0.0
    selected_cbm = 0.0
    by_sup_acc: Dict[int, Dict[str, Any]] = {}

    for r in lines_rows:
        st = r["state"]
        counts_by_state[st] += 1
        if st != "seleccionado":
            continue
        q = float(r["qty"] or 0.0)
        sub_no = round(q * float(r["unit_cost_no_iva"] or 0.0), 2)
        sub_iva = round(q * float(r["unit_cost_with_iva"] or 0.0), 2)
        land = round(q * float(r["landed_unit_cost"] or 0.0), 2)
        cbm = round(q * float(r["cbm_unit"] or 0.0), 4)
        selected_no_iva += sub_no
        selected_with_iva += sub_iva
        selected_landed += land
        selected_units += q
        selected_cbm += cbm

        sid = int(r["supplier_id"])
        if sid not in by_sup_acc:
            origin = str(r["supplier_origin"] or "nacional").strip().lower()
            def_fpct = float(
                params("default_freight_pct_importado" if origin == "importado" else "default_freight_pct_nacional")
                or (55.0 if origin == "importado" else 13.0)
            )
            fpct = float(r["freight_pct"]) if r["freight_pct"] is not None else def_fpct
            by_sup_acc[sid] = {
                "supplier_id": sid,
                "supplier_name": r["supplier_name"],
                "origin": origin,
                "freight_pct": fpct,
                "container_cbm_capacity": float(r["container_cbm_capacity"] or 68.0),
                "lines_count": 0,
                "units": 0.0,
                "subtotal_no_iva": 0.0,
                "subtotal_with_iva": 0.0,
                "landed_total": 0.0,
                "cbm_total": 0.0,
                "max_prod_days": 0,
                "min_multiple_issues": 0,
                "_sup_row": dict(r),
            }
        acc = by_sup_acc[sid]
        acc["lines_count"] += 1
        acc["units"] += q
        acc["subtotal_no_iva"] += sub_no
        acc["subtotal_with_iva"] += sub_iva
        acc["landed_total"] += land
        acc["cbm_total"] += cbm
        acc["max_prod_days"] = max(acc["max_prod_days"], int(r["production_days"] or 0))
        min_q = max(1, int(r["min_order_qty"] or 1))
        mult_q = max(1, int(r["order_multiple"] or 1))
        if q < min_q or (mult_q > 1 and (int(round(q)) % mult_q) != 0):
            acc["min_multiple_issues"] += 1

    merge_candidates = find_mergeable_draft_pos(
        conn,
        by_sup_acc.keys(),
        current_category=cat,
        as_of=as_of,
        params=params,
    )

    by_supplier: List[Dict[str, Any]] = []
    for sid, acc in sorted(by_sup_acc.items(), key=lambda kv: kv[1]["supplier_name"]):
        sub_no = round(acc["subtotal_no_iva"], 2)
        land_tot = round(acc["landed_total"], 2)
        fpct = acc["freight_pct"]
        if acc["origin"] == "importado":
            # En importado el costo registrado ya incluye traída (55% sobre mercancía)
            merch = round(sub_no / (1.0 + fpct / 100.0), 2) if fpct > 0 else sub_no
            freight_amt = round(sub_no - merch, 2)
        else:
            freight_amt = round(max(0.0, land_tot - sub_no), 2)
        cf = _compute_supplier_cashflow(
            {
                "origin": acc["origin"],
                "freight_pct": fpct,
                "freight_days": acc["_sup_row"].get("freight_days"),
                "payment_advance_pct": acc["_sup_row"].get("payment_advance_pct"),
                "payment_delivery_pct": acc["_sup_row"].get("payment_delivery_pct"),
                "payment_credit_pct": acc["_sup_row"].get("payment_credit_pct"),
                "credit_days": acc["_sup_row"].get("credit_days"),
                "payment_trigger_event": acc["_sup_row"].get("payment_trigger_event"),
                "credit_event_label": acc["_sup_row"].get("credit_event_label"),
                "production_days_backup": acc["_sup_row"].get("production_days_backup"),
            },
            subtotal_no_iva=sub_no,
            freight_amount=freight_amt,
            max_prod_days=acc["max_prod_days"],
            as_of=as_of,
            params=params,
        )
        cbm_tot = round(acc["cbm_total"], 2)
        cap_cbm = acc["container_cbm_capacity"]
        by_supplier.append(
            {
                "supplier_id": sid,
                "supplier_name": acc["supplier_name"],
                "origin": acc["origin"],
                "lines_count": acc["lines_count"],
                "units": int(round(acc["units"])),
                "subtotal_no_iva": sub_no,
                "subtotal_with_iva": round(acc["subtotal_with_iva"], 2),
                "freight_pct": fpct,
                "freight_amount": freight_amt,
                "total_landed": land_tot,
                "total_cbm": cbm_tot,
                "container_cbm_capacity": cap_cbm,
                "container_fill_pct": round((cbm_tot / cap_cbm) * 100.0, 1) if cap_cbm > 0 else 0.0,
                "payment_terms_label": cf["terms_label"],
                "cashflow": cf,
                "min_multiple_issues": acc["min_multiple_issues"],
                "mergeable_draft_po": merge_candidates.get(sid),
            }
        )

    selected_no_iva = round(selected_no_iva, 2)
    selected_with_iva = round(selected_with_iva, 2)
    selected_landed = round(selected_landed, 2)
    selected_cbm = round(selected_cbm, 2)
    remaining_balance = round(gross_cap - committed_total - selected_landed, 2) if cat else 0.0
    exceeds_hard_cap = bool(cat and gross_cap > 0 and remaining_balance < -0.01) or bool(
        cat and gross_cap <= 0 and selected_landed > 0
    )

    override_by = sess_d.get("budget_override_approved_by")
    override_limit = sess_d.get("budget_override_limit")
    override_authorized = bool(
        override_by and (override_limit is None or selected_landed <= float(override_limit) + 0.01)
    )
    selected_count = int(counts_by_state.get("seleccionado", 0))
    can_send = bool(selected_count > 0 and (not exceeds_hard_cap or override_authorized))

    return {
        "session_id": int(session_id),
        "kind": sess_d["kind"],
        "category": cat,
        "status": sess_d["status"],
        "budget_gross_cap": round(gross_cap, 2),
        "committed_cost": committed_total,
        "import_basket_pending_cost": round(import_basket_pending, 2),
        "selected_cost_no_iva": selected_no_iva,
        "selected_cost_with_iva": selected_with_iva,
        "selected_landed_cost": selected_landed,
        "remaining_balance": remaining_balance,
        "exceeds_hard_cap": exceeds_hard_cap,
        "override_authorized": override_authorized,
        "override_by": override_by,
        "override_limit": override_limit,
        "override_reason": sess_d.get("budget_override_reason") or "",
        "selected_count": selected_count,
        "selected_units": int(round(selected_units)),
        "selected_cbm": selected_cbm,
        "can_send_to_preview": can_send,
        "counts_by_state": dict(counts_by_state),
        "by_supplier": by_supplier,
    }


def get_session_detail(
    conn: sqlite3.Connection,
    session_id: int,
    *,
    panel_rows: Optional[List[Dict[str, Any]]] = None,
    budgets_by_cat: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Devuelve sesión completa con sus líneas enriquecidas, advertencias, calibración 'Por qué' y totales."""
    sess = conn.execute("SELECT * FROM purchase_sessions WHERE id = ?", (int(session_id),)).fetchone()
    if not sess:
        raise SecurityError(f"Sesión #{session_id} no encontrada.", status_code=404, code="not_found")
    sess_d = dict(sess)
    params = load_param_resolver(conn)
    panel_by_id = {int(r["id"]): r for r in (panel_rows or [])}
    learning_map = get_learning_calibration_map(conn)
    draft_locks = _find_draft_po_product_locks(conn)
    active_locks = _find_active_session_locks(conn, exclude_session_id=int(session_id))

    rows = conn.execute(
        """
        SELECT psl.*, p.sku, p.name AS product_name, p.model_name AS model, p.min_order_qty, p.order_multiple,
               p.status AS product_status, p.photo_key, p.supplier_sku,
               s.name AS supplier_name, s.origin AS supplier_origin
        FROM purchase_session_lines psl
        JOIN products p ON p.id = psl.product_id
        JOIN suppliers s ON s.id = psl.supplier_id
        WHERE psl.session_id = ?
        ORDER BY psl.is_red_line DESC, psl.suggested_qty_snapshot DESC, p.name ASC
        """,
        (int(session_id),),
    ).fetchall()

    lines_out: List[Dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        pid = int(d["product_id"])
        prow = panel_by_id.get(pid, {})
        qty = float(d["qty"] or 0.0)
        sug = float(d["suggested_qty_snapshot"] or 0.0)
        avail = float(prow.get("available_today") or 0.0)
        inc = float(prow.get("incoming_qty") or 0.0)
        mdem = float(prow.get("sales_avg_monthly") or prow.get("weighted_monthly_demand") or 0.0)

        warns = _compute_line_warnings(
            qty=qty,
            suggested_qty=sug,
            available_today=avail,
            incoming_qty=inc,
            monthly_demand=mdem,
            min_order_qty=int(d.get("min_order_qty") or 1),
            order_multiple=int(d.get("order_multiple") or 1),
            params=params,
            category=d["category"] or sess_d.get("category") or "",
        )
        cal = learning_map.get((d["category"], int(d["supplier_id"])))
        why_base = str(prow.get("why_replenish") or "")
        why_cal = f"{why_base} · {cal['calibration_note']}" if (why_base and cal) else (cal["calibration_note"] if cal else why_base)

        lock_info = None
        if pid in draft_locks and d["state"] not in ("oc_borrador", "oc_confirmada"):
            lock_info = {"type": "draft_po", "ref": draft_locks[pid]["po_number"], "po_id": draft_locks[pid]["po_id"]}
        elif pid in active_locks:
            al = active_locks[pid]
            lock_info = {
                "type": "import_basket" if al["kind"] == "canasta_importacion" else "other_session",
                "session_id": al["session_id"],
                "state": al["state"],
                "supplier_name": al.get("supplier_name"),
            }

        is_locked = bool(
            d["state"] in ("en_previsualizacion", "aprobado", "oc_borrador", "oc_confirmada")
            or lock_info is not None
        )

        lines_out.append(
            {
                **d,
                "is_import_supplier": str(d.get("supplier_origin") or "").lower() == "importado",
                "line_cost_no_iva": round(qty * float(d["unit_cost_no_iva"] or 0.0), 2),
                "line_cost_with_iva": round(qty * float(d["unit_cost_with_iva"] or 0.0), 2),
                "line_landed_cost": round(qty * float(d["landed_unit_cost"] or 0.0), 2),
                "line_cbm": round(qty * float(d["cbm_unit"] or 0.0), 4),
                "available_today": avail,
                "incoming_qty": inc,
                "total_to_sell": float(prow.get("total_to_sell") or (avail + inc)),
                "coverage_months": prow.get("coverage_months"),
                "semaphore_overall": _extract_semaphore_overall(prow, default="rojo" if d["is_red_line"] else "verde"),
                "semaphore_availability": _extract_semaphore_availability(prow) or None,
                "is_top": bool(prow.get("is_top")),
                "has_overdue_po_90d": bool(prow.get("has_overdue_po_90d")),
                "overdue_90_qty": float(prow.get("overdue_90_qty") or 0.0),
                "why_replenish": why_cal,
                "learning_note": cal["calibration_note"] if cal else "",
                "photo_product_url": prow.get("photo_product_url"),
                "photo_finish_url": prow.get("photo_finish_url"),
                "locked": is_locked,
                "lock_info": lock_info,
                **warns,
            }
        )

    totals = compute_session_totals(conn, int(session_id), budgets_by_cat=budgets_by_cat)
    try:
        close_summary = json.loads(sess_d.get("close_summary_json") or "{}")
    except Exception:
        close_summary = {}
    sess_d.pop("close_summary_json", None)
    sess_d["close_summary"] = close_summary

    return {
        "session": sess_d,
        "lines": lines_out,
        "totals": totals,
        "discard_reasons": _get_discard_reasons(params),
    }


def update_session_line(
    conn: sqlite3.Connection,
    *,
    session_id: int,
    line_id: int,
    payload: Dict[str, Any],
    user: Dict[str, Any],
    panel_rows: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Actualiza selección, cantidad, posposición o descarte de una línea con control optimista y anti-duplicidad."""
    authorize_action(conn, user, "purchase_session_manage", reason="Actualización de línea en sesión de compra")

    sess = conn.execute("SELECT * FROM purchase_sessions WHERE id = ?", (int(session_id),)).fetchone()
    if not sess:
        raise SecurityError(f"Sesión #{session_id} no encontrada.", status_code=404, code="not_found")
    if sess["status"] != "abierta":
        raise SecurityError("No se pueden editar líneas en una sesión cerrada.", status_code=409, code="session_closed")

    line = conn.execute(
        """
        SELECT psl.*, s.origin AS supplier_origin, s.name AS supplier_name
        FROM purchase_session_lines psl
        JOIN suppliers s ON s.id = psl.supplier_id
        WHERE psl.id = ? AND psl.session_id = ?
        """,
        (int(line_id), int(session_id)),
    ).fetchone()
    if not line:
        raise SecurityError("Línea de sesión no encontrada.", status_code=404, code="not_found")

    expected_ver = payload.get("version")
    if expected_ver is not None and int(expected_ver) != int(line["version"]):
        raise SecurityError(
            "La línea fue modificada por otro usuario. Recarga la sesión para ver los cambios recientes.",
            status_code=409,
            code="version_conflict",
        )

    if line["state"] in ("en_previsualizacion", "aprobado", "oc_borrador", "oc_confirmada"):
        raise SecurityError(
            f"Esta línea ya está bloqueada en estado '{line['state']}' y no puede modificarse.",
            status_code=409,
            code="line_locked",
        )

    params = load_param_resolver(conn)
    valid_reasons = _get_discard_reasons(params)
    now = now_iso()

    new_state = str(payload.get("state") or line["state"]).strip().lower()
    if new_state not in ("sugerido", "seleccionado", "pospuesto", "descartado"):
        raise ValidationSecurityError(f"Estado de línea no permitido en edición: {new_state}")

    new_qty = float(line["qty"])
    qty_edited = int(line["qty_edited"] or 0)
    qty_edited_by = line["qty_edited_by"]
    qty_edited_at = line["qty_edited_at"]
    if "qty" in payload and payload["qty"] is not None:
        raw_q = float(payload["qty"])
        if raw_q < 0:
            raise ValidationSecurityError("La cantidad a comprar no puede ser negativa.")
        if abs(raw_q - float(line["qty"])) > 0.0001:
            new_qty = raw_q
            if abs(new_qty - float(line["suggested_qty_snapshot"])) > 0.0001:
                qty_edited = 1
                qty_edited_by = user["username"]
                qty_edited_at = now
            else:
                qty_edited = 0
                qty_edited_by = None
                qty_edited_at = None
            record_audit(
                conn,
                user=user,
                entity_type="purchase_session_line",
                entity_id=int(line_id),
                product_id=int(line["product_id"]),
                field_name="session_line_qty",
                old_value=line["qty"],
                new_value=new_qty,
                reason=f"Ajuste de cantidad en sesión #{session_id}",
            )

    reason_code = str(payload.get("reason_code") if "reason_code" in payload else (line["reason_code"] or "")).strip()
    reason_text = str(payload.get("reason_text") if "reason_text" in payload else (line["reason_text"] or "")).strip()
    review_date = payload.get("review_date") if "review_date" in payload else line["review_date"]

    if new_state == "pospuesto":
        if not review_date or not parse_date(str(review_date)):
            raise ValidationSecurityError("Para posponer una línea debes indicar una fecha de revisión válida (YYYY-MM-DD).")
    if new_state == "descartado":
        if not reason_code:
            raise ValidationSecurityError("Debes seleccionar un motivo para descartar la línea.")
        if valid_reasons and reason_code not in valid_reasons:
            raise ValidationSecurityError(f"Motivo inválido. Opciones permitidas: {', '.join(valid_reasons)}")
        if reason_code == "otro" and not reason_text:
            raise ValidationSecurityError("Cuando el motivo es 'otro' debes escribir el detalle del motivo.")

    # Si se selecciona una línea: aplicar anti-duplicidad (Criterio b) y ruteo a canasta de importación (Criterio f)
    routed_to_basket: Optional[Dict[str, Any]] = None
    if new_state == "seleccionado":
        if new_qty <= 0:
            raise ValidationSecurityError("Para seleccionar una línea la cantidad a comprar debe ser mayor a cero.")

        draft_locks = _find_draft_po_product_locks(conn)
        if int(line["product_id"]) in draft_locks:
            po_info = draft_locks[int(line["product_id"])]
            raise SecurityError(
                f"Este producto ya está en la OC en borrador {po_info['po_number']} y no se puede volver a seleccionar.",
                status_code=409,
                code="duplicate_draft_po",
            )
        prop_locks = _find_active_proposal_product_locks(conn)
        if int(line["product_id"]) in prop_locks:
            raise SecurityError(
                f"Este producto ya está en aprobación (Propuesta #{prop_locks[int(line['product_id'])]['proposal_id']}).",
                status_code=409,
                code="duplicate_in_approval",
            )
        active_locks = _find_active_session_locks(conn, exclude_session_id=int(session_id))
        if int(line["product_id"]) in active_locks:
            al = active_locks[int(line["product_id"])]
            raise SecurityError(
                f"Este producto ya está activo en otra sesión/canasta (#{al['session_id']}, estado: {al['state']}).",
                status_code=409,
                code="duplicate_active_session",
            )

        # Criterio (f): si es sesión semanal y proveedor importado (Hangkai, G&C, ADS), acumular en canasta
        if sess["kind"] == "semanal" and str(line["supplier_origin"] or "").strip().lower() == "importado":
            basket = _ensure_open_import_basket(conn, int(line["supplier_id"]), user)
            basket_id = int(basket["id"])
            try:
                conn.execute(
                    """
                    INSERT INTO purchase_session_lines (
                        session_id, product_id, supplier_id, category, subcategory,
                        suggested_qty_snapshot, qty, qty_edited, qty_edited_by, qty_edited_at,
                        state, reason_code, reason_text,
                        unit_cost_no_iva, unit_cost_with_iva, landed_unit_cost, cbm_unit,
                        is_red_line, is_top_stockout, source_session_id, source_category,
                        updated_by, updated_at, version
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'seleccionado', '', '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                    ON CONFLICT(session_id, product_id) DO UPDATE SET
                        qty = excluded.qty,
                        qty_edited = excluded.qty_edited,
                        qty_edited_by = excluded.qty_edited_by,
                        qty_edited_at = excluded.qty_edited_at,
                        state = 'seleccionado',
                        source_session_id = excluded.source_session_id,
                        source_category = excluded.source_category,
                        updated_by = excluded.updated_by,
                        updated_at = excluded.updated_at,
                        version = purchase_session_lines.version + 1
                    """,
                    (
                        basket_id,
                        int(line["product_id"]),
                        int(line["supplier_id"]),
                        line["category"],
                        line["subcategory"],
                        float(line["suggested_qty_snapshot"]),
                        new_qty,
                        qty_edited,
                        qty_edited_by,
                        qty_edited_at,
                        float(line["unit_cost_no_iva"]),
                        float(line["unit_cost_with_iva"]),
                        float(line["landed_unit_cost"]),
                        float(line["cbm_unit"]),
                        int(line["is_red_line"]),
                        int(line["is_top_stockout"]),
                        int(session_id),
                        sess["category"] or line["category"],
                        user["username"],
                        now,
                    ),
                )
            except sqlite3.IntegrityError:
                raise SecurityError(
                    "Este producto ya está seleccionado o en aprobación en otra sesión/canasta.",
                    status_code=409,
                    code="duplicate_active_session",
                )
            # La línea de la sesión semanal queda registrada como cubierta por canasta de importación
            cur_upd_imp = conn.execute(
                """
                UPDATE purchase_session_lines
                SET qty = ?, qty_edited = ?, qty_edited_by = ?, qty_edited_at = ?,
                    state = 'ya_cubierto', reason_code = 'en_canasta_importacion',
                    reason_text = ?, updated_by = ?, updated_at = ?, version = version + 1
                WHERE id = ? AND version = ?
                """,
                (
                    new_qty,
                    qty_edited,
                    qty_edited_by,
                    qty_edited_at,
                    f"Acumulado en canasta de importación #{basket_id} ({line['supplier_name']})",
                    user["username"],
                    now,
                    int(line_id),
                    int(line["version"]),
                ),
            )
            if cur_upd_imp.rowcount != 1:
                raise SecurityError(
                    "La línea fue modificada simultáneamente por otro usuario. Recarga la sesión.",
                    status_code=409,
                    code="version_conflict",
                )
            record_audit(
                conn,
                user=user,
                entity_type="purchase_session_line",
                entity_id=int(line_id),
                product_id=int(line["product_id"]),
                field_name="import_basket_add",
                old_value=line["state"],
                new_value=f"canasta#{basket_id}:qty={new_qty}",
                reason=f"Línea de importación acumulada en canasta de {line['supplier_name']}",
            )
            routed_to_basket = {"basket_id": basket_id, "supplier_id": int(line["supplier_id"]), "supplier_name": line["supplier_name"]}
        else:
            try:
                cur_upd = conn.execute(
                    """
                    UPDATE purchase_session_lines
                    SET qty = ?, qty_edited = ?, qty_edited_by = ?, qty_edited_at = ?,
                        state = 'seleccionado', reason_code = '', reason_text = '',
                        review_date = NULL, updated_by = ?, updated_at = ?, version = version + 1
                    WHERE id = ? AND version = ?
                    """,
                    (new_qty, qty_edited, qty_edited_by, qty_edited_at, user["username"], now, int(line_id), int(line["version"])),
                )
                if cur_upd.rowcount != 1:
                    raise SecurityError(
                        "La línea fue modificada simultáneamente por otro usuario. Recarga la sesión.",
                        status_code=409,
                        code="version_conflict",
                    )
            except sqlite3.IntegrityError:
                raise SecurityError(
                    "Este producto ya está seleccionado, en aprobación o en OC borrador en otra sesión.",
                    status_code=409,
                    code="duplicate_active_session",
                )
            if line["state"] != "seleccionado":
                record_audit(
                    conn,
                    user=user,
                    entity_type="purchase_session_line",
                    entity_id=int(line_id),
                    product_id=int(line["product_id"]),
                    field_name="session_line_state",
                    old_value=line["state"],
                    new_value="seleccionado",
                    reason=f"Selección en sesión #{session_id} (cant. {int(round(new_qty))})",
                )
    else:
        cur_upd_else = conn.execute(
            """
            UPDATE purchase_session_lines
            SET qty = ?, qty_edited = ?, qty_edited_by = ?, qty_edited_at = ?,
                state = ?, reason_code = ?, reason_text = ?, review_date = ?,
                updated_by = ?, updated_at = ?, version = version + 1
            WHERE id = ? AND version = ?
            """,
            (
                new_qty,
                qty_edited,
                qty_edited_by,
                qty_edited_at,
                new_state,
                reason_code,
                reason_text,
                str(review_date) if (new_state == "pospuesto" and review_date) else None,
                user["username"],
                now,
                int(line_id),
                int(line["version"]),
            ),
        )
        if cur_upd_else.rowcount != 1:
            raise SecurityError(
                "La línea fue modificada simultáneamente por otro usuario. Recarga la sesión.",
                status_code=409,
                code="version_conflict",
            )
        if line["state"] != new_state or reason_code != (line["reason_code"] or ""):
            record_audit(
                conn,
                user=user,
                entity_type="purchase_session_line",
                entity_id=int(line_id),
                product_id=int(line["product_id"]),
                field_name="session_line_state",
                old_value=line["state"],
                new_value=new_state,
                reason=f"{reason_code}: {reason_text}".strip(": ") or f"Cambio de estado en sesión #{session_id}",
            )

    conn.execute("UPDATE purchase_sessions SET version = version + 1 WHERE id = ?", (int(session_id),))
    updated_row = dict(conn.execute("SELECT * FROM purchase_session_lines WHERE id = ?", (int(line_id),)).fetchone())
    totals = compute_session_totals(conn, int(session_id))
    return {
        "ok": True,
        "line": updated_row,
        "routed_to_basket": routed_to_basket,
        "totals": totals,
    }


def bulk_select_session_lines(
    conn: sqlite3.Connection,
    *,
    session_id: int,
    action: str,
    filters: Optional[Dict[str, Any]],
    user: Dict[str, Any],
    panel_rows: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Atajos de selección masiva en servidor con auditoría en bloque (`record_bulk_audit`)."""
    authorize_action(conn, user, "purchase_session_manage", reason=f"Atajo de selección: {action}")
    sess = conn.execute("SELECT * FROM purchase_sessions WHERE id = ?", (int(session_id),)).fetchone()
    if not sess:
        raise SecurityError(f"Sesión #{session_id} no encontrada.", status_code=404, code="not_found")
    if sess["status"] != "abierta":
        raise SecurityError("No se pueden modificar líneas en una sesión cerrada.", status_code=409, code="session_closed")

    act = str(action or "").strip().lower()
    valid_actions = {
        "all_filtered",
        "by_semaphore",
        "by_supplier",
        "by_subcategory",
        "only_top_stockout",
        "deselect_all",
    }
    if act not in valid_actions:
        raise ValidationSecurityError(f"Atajo de selección no válido: {act}")

    flt = filters or {}
    panel_by_id = {int(r["id"]): r for r in (panel_rows or [])}
    now = now_iso()

    rows = conn.execute(
        """
        SELECT psl.*, p.sku, p.name AS product_name, s.name AS supplier_name, s.origin AS supplier_origin
        FROM purchase_session_lines psl
        JOIN products p ON p.id = psl.product_id
        JOIN suppliers s ON s.id = psl.supplier_id
        WHERE psl.session_id = ?
        """,
        (int(session_id),),
    ).fetchall()

    if act == "deselect_all":
        audit_entries: List[Dict[str, Any]] = []
        updated = 0
        for r in rows:
            if r["state"] != "seleccionado":
                continue
            conn.execute(
                """
                UPDATE purchase_session_lines
                SET state = 'sugerido', updated_by = ?, updated_at = ?, version = version + 1
                WHERE id = ?
                """,
                (user["username"], now, int(r["id"])),
            )
            audit_entries.append(
                {
                    "entity_type": "purchase_session_line",
                    "entity_id": int(r["id"]),
                    "product_id": int(r["product_id"]),
                    "field_name": "session_line_state",
                    "old_value": "seleccionado",
                    "new_value": "sugerido",
                    "reason": f"Deseleccionar todo en sesión #{session_id}",
                }
            )
            updated += 1
        if audit_entries:
            record_bulk_audit(conn, user=user, entries=audit_entries, batch_group_id=f"ps-deselect-{session_id}-{uuid.uuid4().hex[:8]}")
        conn.execute("UPDATE purchase_sessions SET version = version + 1 WHERE id = ?", (int(session_id),))
        return {
            "ok": True,
            "action": act,
            "updated_count": updated,
            "basket_routed_count": 0,
            "skipped_count": 0,
            "totals": compute_session_totals(conn, int(session_id)),
        }

    draft_locks = _find_draft_po_product_locks(conn)
    prop_locks = _find_active_proposal_product_locks(conn)
    active_locks = _find_active_session_locks(conn, exclude_session_id=int(session_id))

    search_q = str(flt.get("search") or "").strip().lower()
    sem_f = str(flt.get("semaphore") or "").strip().lower()
    sup_f = flt.get("supplier_id")
    subcat_f = str(flt.get("subcategory") or "").strip().lower()
    pid_filter = {int(x) for x in flt.get("product_ids") or []} if flt.get("product_ids") else None

    updated = 0
    basket_routed = 0
    skipped = 0
    audit_entries = []

    for r in rows:
        pid = int(r["product_id"])
        prow = panel_by_id.get(pid, {})
        if pid_filter is not None and pid not in pid_filter:
            continue
        if search_q and search_q not in f"{r['sku']} {r['product_name']} {r['supplier_name']}".lower():
            continue
        if act == "by_semaphore":
            sem_val = _extract_semaphore_overall(prow, default="rojo" if r["is_red_line"] else "verde")
            if sem_f and sem_val != sem_f:
                continue
        elif act == "by_supplier":
            if sup_f and int(r["supplier_id"]) != int(sup_f):
                continue
        elif act == "by_subcategory":
            if subcat_f and str(r["subcategory"] or "").strip().lower() != subcat_f:
                continue
        elif act == "only_top_stockout":
            if not int(r["is_top_stockout"] or 0):
                continue
        else:
            # all_filtered aplica todos los filtros presentes
            if sem_f:
                sem_val = _extract_semaphore_overall(prow, default="rojo" if r["is_red_line"] else "verde")
                if sem_val != sem_f:
                    continue
            if sup_f and int(r["supplier_id"]) != int(sup_f):
                continue
            if subcat_f and str(r["subcategory"] or "").strip().lower() != subcat_f:
                continue

        if r["state"] in ("seleccionado", "en_previsualizacion", "aprobado", "oc_borrador", "oc_confirmada", "ya_cubierto"):
            skipped += 1
            continue
        if float(r["qty"] or 0.0) <= 0:
            skipped += 1
            continue
        if pid in draft_locks or pid in prop_locks or pid in active_locks:
            skipped += 1
            continue

        if sess["kind"] == "semanal" and str(r["supplier_origin"] or "").strip().lower() == "importado":
            basket = _ensure_open_import_basket(conn, int(r["supplier_id"]), user)
            basket_id = int(basket["id"])
            try:
                conn.execute(
                    """
                    INSERT INTO purchase_session_lines (
                        session_id, product_id, supplier_id, category, subcategory,
                        suggested_qty_snapshot, qty, qty_edited, qty_edited_by, qty_edited_at,
                        state, unit_cost_no_iva, unit_cost_with_iva, landed_unit_cost, cbm_unit,
                        is_red_line, is_top_stockout, source_session_id, source_category,
                        updated_by, updated_at, version
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'seleccionado', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                    ON CONFLICT(session_id, product_id) DO UPDATE SET
                        qty = excluded.qty, state = 'seleccionado',
                        updated_by = excluded.updated_by, updated_at = excluded.updated_at,
                        version = purchase_session_lines.version + 1
                    """,
                    (
                        basket_id,
                        pid,
                        int(r["supplier_id"]),
                        r["category"],
                        r["subcategory"],
                        float(r["suggested_qty_snapshot"]),
                        float(r["qty"]),
                        int(r["qty_edited"] or 0),
                        r["qty_edited_by"],
                        r["qty_edited_at"],
                        float(r["unit_cost_no_iva"]),
                        float(r["unit_cost_with_iva"]),
                        float(r["landed_unit_cost"]),
                        float(r["cbm_unit"]),
                        int(r["is_red_line"]),
                        int(r["is_top_stockout"]),
                        int(session_id),
                        sess["category"] or r["category"],
                        user["username"],
                        now,
                    ),
                )
                conn.execute(
                    """
                    UPDATE purchase_session_lines
                    SET state = 'ya_cubierto', reason_code = 'en_canasta_importacion',
                        reason_text = ?, updated_by = ?, updated_at = ?, version = version + 1
                    WHERE id = ?
                    """,
                    (f"Acumulado en canasta de importación #{basket_id} ({r['supplier_name']})", user["username"], now, int(r["id"])),
                )
                basket_routed += 1
                audit_entries.append(
                    {
                        "entity_type": "purchase_session_line",
                        "entity_id": int(r["id"]),
                        "product_id": pid,
                        "field_name": "import_basket_add",
                        "old_value": r["state"],
                        "new_value": f"canasta#{basket_id}",
                        "reason": f"Atajo {act} -> canasta de {r['supplier_name']}",
                    }
                )
            except sqlite3.IntegrityError:
                skipped += 1
            continue

        try:
            conn.execute(
                """
                UPDATE purchase_session_lines
                SET state = 'seleccionado', reason_code = '', reason_text = '',
                    review_date = NULL, updated_by = ?, updated_at = ?, version = version + 1
                WHERE id = ?
                """,
                (user["username"], now, int(r["id"])),
            )
            updated += 1
            audit_entries.append(
                {
                    "entity_type": "purchase_session_line",
                    "entity_id": int(r["id"]),
                    "product_id": pid,
                    "field_name": "session_line_state",
                    "old_value": r["state"],
                    "new_value": "seleccionado",
                    "reason": f"Atajo {act} en sesión #{session_id}",
                }
            )
        except sqlite3.IntegrityError:
            skipped += 1

    if audit_entries:
        record_bulk_audit(conn, user=user, entries=audit_entries, batch_group_id=f"ps-sel-{session_id}-{uuid.uuid4().hex[:8]}")
    conn.execute("UPDATE purchase_sessions SET version = version + 1 WHERE id = ?", (int(session_id),))
    return {
        "ok": True,
        "action": act,
        "updated_count": updated,
        "basket_routed_count": basket_routed,
        "skipped_count": skipped,
        "totals": compute_session_totals(conn, int(session_id)),
    }


def authorize_session_budget_override(
    conn: sqlite3.Connection,
    *,
    session_id: int,
    user: Dict[str, Any],
    password: Optional[str],
    reason: Optional[str],
    authorized_limit: Optional[float] = None,
) -> Dict[str, Any]:
    """Autorización de Dirección con contraseña personal para exceder el tope duro de la categoría (Criterio c)."""
    auth_info = authorize_action(
        conn,
        user,
        "purchase_budget_override",
        password=password,
        reason=reason,
    )
    sess = conn.execute("SELECT * FROM purchase_sessions WHERE id = ?", (int(session_id),)).fetchone()
    if not sess:
        raise SecurityError(f"Sesión #{session_id} no encontrada.", status_code=404, code="not_found")
    if sess["status"] != "abierta":
        raise SecurityError("La sesión ya está cerrada.", status_code=409, code="session_closed")

    totals = compute_session_totals(conn, int(session_id))
    selected_cost = round(float(totals["selected_landed_cost"] or 0.0), 2)
    if authorized_limit is None or authorized_limit == "":
        limit_val = selected_cost
    else:
        try:
            limit_val = round(float(authorized_limit), 2)
        except (TypeError, ValueError):
            raise SecurityError("El límite autorizado debe ser un monto numérico válido.", status_code=400, code="invalid_authorized_limit")
        if limit_val < selected_cost:
            raise SecurityError(
                f"El límite autorizado ({limit_val:,.2f}) no puede ser menor al monto seleccionado actual ({selected_cost:,.2f}).",
                status_code=400,
                code="authorized_limit_below_selected",
            )

    now = now_iso()
    conn.execute(
        """
        UPDATE purchase_sessions
        SET budget_override_approved_by = ?, budget_override_approved_at = ?,
            budget_override_limit = ?, budget_override_reason = ?, version = version + 1
        WHERE id = ?
        """,
        (user["username"], now, round(limit_val, 2), auth_info["reason"], int(session_id)),
    )
    record_audit(
        conn,
        user=user,
        entity_type="purchase_session",
        entity_id=int(session_id),
        field_name="budget_override",
        old_value=totals["budget_gross_cap"],
        new_value=round(limit_val, 2),
        reason=auth_info["reason"],
        on_behalf_of=auth_info["on_behalf_of"],
    )
    return {"ok": True, "totals": compute_session_totals(conn, int(session_id))}


def send_session_to_preview(
    conn: sqlite3.Connection,
    *,
    session_id: int,
    user: Dict[str, Any],
    notes: str = "",
    idempotency_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Envía únicamente las líneas seleccionadas de la sesión/canasta a previsualización (Criterios a, b, c)."""
    authorize_action(conn, user, "purchase_session_manage", reason=notes or "Envío de sesión a previsualización")
    sess = conn.execute("SELECT * FROM purchase_sessions WHERE id = ?", (int(session_id),)).fetchone()
    if not sess:
        raise SecurityError(f"Sesión #{session_id} no encontrada.", status_code=404, code="not_found")
    if sess["status"] != "abierta":
        raise SecurityError("No se puede enviar a previsualización desde una sesión cerrada.", status_code=409, code="session_closed")

    if idempotency_key:
        existing_prop = conn.execute(
            "SELECT * FROM order_proposals WHERE idempotency_key = ? LIMIT 1",
            (str(idempotency_key).strip(),),
        ).fetchone()
        if existing_prop:
            return {"ok": True, "idempotent_replay": True, "proposal_id": int(existing_prop["id"]), "preview": build_proposal_preview_grouped(conn, int(existing_prop["id"]))}

    selected_rows = conn.execute(
        """
        SELECT psl.*, p.sku, p.name AS product_name, p.min_order_qty, p.order_multiple
        FROM purchase_session_lines psl
        JOIN products p ON p.id = psl.product_id
        WHERE psl.session_id = ? AND psl.state = 'seleccionado' AND psl.qty > 0
        ORDER BY psl.supplier_id, p.name
        """,
        (int(session_id),),
    ).fetchall()
    if not selected_rows:
        raise ValidationSecurityError("Selecciona al menos una línea antes de enviar a previsualización.")

    # Criterio (b): revalidar que ningún producto ya tenga OC en borrador
    draft_locks = _find_draft_po_product_locks(conn)
    for r in selected_rows:
        if int(r["product_id"]) in draft_locks:
            po_num = draft_locks[int(r["product_id"])]["po_number"]
            raise SecurityError(
                f"El producto {r['sku']} ya tiene una OC en borrador ({po_num}) y no puede enviarse.",
                status_code=409,
                code="duplicate_draft_po",
            )

    # Criterio (c): revalidar tope duro de categoría en sesiones semanales y canastas de importación (Brecha 1.2)
    totals = compute_session_totals(conn, int(session_id))
    if sess["kind"] == "semanal" and totals["exceeds_hard_cap"] and not totals["override_authorized"]:
        raise SecurityError(
            "El monto seleccionado excede el tope duro de la categoría. Se requiere autorización de Dirección con contraseña para enviar.",
            status_code=403,
            code="budget_cap_exceeded",
        )
    if sess["kind"] == "canasta_importacion" and not totals["override_authorized"]:
        basket_by_cat: Dict[str, float] = defaultdict(float)
        for r in selected_rows:
            rcat = str(r["source_category"] or r["category"] or "").strip()
            if rcat:
                basket_by_cat[rcat] += float(r["qty"] or 0.0) * float(r["landed_unit_cost"] or 0.0)
        exceeded_cats: List[str] = []
        for rcat, amt in basket_by_cat.items():
            row_bc = conn.execute("SELECT data_json FROM budget_cache WHERE category = ?", (rcat,)).fetchone()
            cb: Dict[str, Any] = {}
            if row_bc:
                try:
                    cb = json.loads(row_bc["data_json"])
                except Exception:
                    cb = {}
            gcap = float(cb.get("gross_cap") or 0.0)
            comm_raw = cb["committed"] if cb.get("committed") is not None else (cb.get("steps") or {}).get("C")
            comm_po = float(comm_raw or 0.0)
            # Igual que la sesión semanal: sumar propuestas activas ('enviado') + otras canastas abiertas de la misma categoría
            pend_row = conn.execute(
                """
                SELECT COALESCE(SUM(opl.requested_qty * opl.landed_unit_cost), 0.0) AS pending_cost
                FROM order_proposal_lines opl
                JOIN order_proposals op ON op.id = opl.proposal_id
                JOIN products p ON p.id = opl.product_id
                WHERE op.status = 'enviado' AND opl.line_status = 'pendiente'
                  AND p.category = ?
                """,
                (rcat,),
            ).fetchone()
            other_pend = float(pend_row["pending_cost"] or 0.0) if pend_row else 0.0
            other_bask_row = conn.execute(
                """
                SELECT COALESCE(SUM(psl.qty * psl.landed_unit_cost), 0.0) AS other_basket_cost
                FROM purchase_session_lines psl
                JOIN purchase_sessions ps ON ps.id = psl.session_id
                WHERE ps.kind = 'canasta_importacion' AND ps.status = 'abierta'
                  AND ps.id <> ? AND psl.state = 'seleccionado'
                  AND COALESCE(NULLIF(psl.source_category, ''), psl.category) = ?
                """,
                (int(session_id), rcat),
            ).fetchone()
            other_bask = float(other_bask_row["other_basket_cost"] or 0.0) if other_bask_row else 0.0
            total_committed_plus_basket = round(comm_po + other_pend + other_bask + amt, 2)
            exceeds_cat = (gcap > 0 and total_committed_plus_basket > gcap + 0.01) or (
                gcap <= 0 and amt > 0.01
            )
            if exceeds_cat:
                exceeded_cats.append(
                    f"{rcat} (tope {gcap:,.0f}, comprometido+canasta {total_committed_plus_basket:,.0f})"
                )
        if exceeded_cats:
            raise SecurityError(
                "La canasta excede el tope duro de categoría ("
                + "; ".join(exceeded_cats)
                + "). Se requiere autorización de Dirección con contraseña y registro en bitácora (budget-override) antes de cerrar y enviar.",
                status_code=403,
                code="budget_cap_exceeded",
            )

    params = load_param_resolver(conn)
    iva_rate = _get_purchase_iva_rate(params, category=sess["category"])
    now = now_iso()
    today = today_iso()
    cat_label = sess["category"] or (
        "Canasta importación"
        if sess["kind"] == "canasta_importacion"
        else "Múltiples categorías"
    )
    cycle_name = (
        f"Canasta {today} (Sesión #{session_id})"
        if sess["kind"] == "canasta_importacion"
        else f"Sesión #{session_id} · {cat_label} ({today})"
    )

    total_landed = round(sum(float(r["qty"]) * float(r["landed_unit_cost"] or 0.0) for r in selected_rows), 2)
    total_cbm = round(sum(float(r["qty"]) * float(r["cbm_unit"] or 0.0) for r in selected_rows), 2)

    cur = conn.execute(
        """
        INSERT INTO order_proposals (
            cycle_name, category, status, submitted_by, submitted_at,
            total_cost_landed, total_cbm, out_of_budget_lines_count,
            session_id, budget_override_by, budget_override_reason, idempotency_key, created_at
        ) VALUES (?, ?, 'enviado', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            cycle_name,
            cat_label,
            user["username"],
            now,
            total_landed,
            total_cbm,
            len(selected_rows) if totals["exceeds_hard_cap"] else 0,
            int(session_id),
            sess["budget_override_approved_by"],
            sess["budget_override_reason"] or "",
            idempotency_key,
            now,
        ),
    )
    proposal_id = int(cur.lastrowid)

    for r in selected_rows:
        qty = float(r["qty"])
        line_cbm = round(qty * float(r["cbm_unit"] or 0.0), 4)
        opl_cur = conn.execute(
            """
            INSERT INTO order_proposal_lines (
                proposal_id, product_id, supplier_id, suggested_qty, requested_qty,
                unit_cost, unit_cost_with_iva, iva_rate_applied, landed_unit_cost,
                cbm_total, is_exhibition_line, is_out_of_budget, line_status,
                line_reason, edited_by, edited_at, session_line_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 'pendiente', ?, ?, ?, ?)
            """,
            (
                proposal_id,
                int(r["product_id"]),
                int(r["supplier_id"]),
                float(r["suggested_qty_snapshot"]),
                qty,
                float(r["unit_cost_no_iva"]),
                float(r["unit_cost_with_iva"]),
                iva_rate,
                float(r["landed_unit_cost"]),
                line_cbm,
                1 if totals["exceeds_hard_cap"] else 0,
                notes or "",
                r["qty_edited_by"],
                r["qty_edited_at"],
                int(r["id"]),
            ),
        )
        opl_id = int(opl_cur.lastrowid)
        conn.execute(
            """
            UPDATE purchase_session_lines
            SET state = 'en_previsualizacion', proposal_id = ?, proposal_line_id = ?,
                updated_by = ?, updated_at = ?, version = version + 1
            WHERE id = ?
            """,
            (proposal_id, opl_id, user["username"], now, int(r["id"])),
        )

    # Consumir el override presupuestal al enviar para impedir reutilizarlo en otro lote (Claude C2)
    conn.execute(
        """
        UPDATE purchase_sessions
        SET budget_override_approved_by = NULL, budget_override_approved_at = NULL,
            budget_override_limit = NULL, budget_override_reason = '', version = version + 1
        WHERE id = ?
        """,
        (int(session_id),),
    )
    record_audit(
        conn,
        user=user,
        entity_type="order_proposal",
        entity_id=proposal_id,
        field_name="status",
        old_value="seleccionado",
        new_value="enviado",
        reason=notes or f"Envío a previsualización desde sesión #{session_id} ({len(selected_rows)} líneas)",
    )
    return {
        "ok": True,
        "proposal_id": proposal_id,
        "preview": build_proposal_preview_grouped(conn, proposal_id),
    }


def build_proposal_preview_grouped(
    conn: sqlite3.Connection,
    proposal_id: int,
    *,
    photo_resolver: Optional[Any] = None,
) -> Dict[str, Any]:
    """Construye la previsualización agrupada por proveedor con subtotal, flete, CBM, mínimos/múltiplos y opción de fusión."""
    prop = conn.execute("SELECT * FROM order_proposals WHERE id = ?", (int(proposal_id),)).fetchone()
    if not prop:
        return {"proposal": None, "suppliers": [], "lines": [], "total_cost": 0.0, "total_units": 0, "total_cbm": 0.0}
    prop_d = dict(prop)
    params = load_param_resolver(conn)
    as_of = get_as_of_date(conn)

    lines_rows = conn.execute(
        """
        SELECT l.*, p.sku, p.photo_key, p.supplier_sku, p.name AS product_name, p.category,
               p.min_order_qty, p.order_multiple, p.production_days,
               s.name AS supplier_name, s.origin AS supplier_origin, s.freight_pct,
               s.freight_days, s.payment_advance_pct, s.payment_delivery_pct,
               s.payment_credit_pct, s.credit_days, s.payment_trigger_event,
               s.credit_event_label, s.production_days_backup, s.container_cbm_capacity,
               po.status AS po_status, po.po_number AS po_number
        FROM order_proposal_lines l
        JOIN products p ON p.id = l.product_id
        JOIN suppliers s ON s.id = l.supplier_id
        LEFT JOIN purchase_orders po ON po.id = l.po_id
        WHERE l.proposal_id = ?
        ORDER BY s.name, p.name
        """,
        (int(proposal_id),),
    ).fetchall()

    supplier_ids = {int(r["supplier_id"]) for r in lines_rows}
    merge_map = find_mergeable_draft_pos(
        conn,
        supplier_ids,
        current_category=prop_d.get("category") or "",
        as_of=as_of,
        params=params,
    )

    lines_out: List[Dict[str, Any]] = []
    by_sup: Dict[int, Dict[str, Any]] = {}
    tot_units = 0.0
    tot_no_iva = 0.0
    tot_with_iva = 0.0
    tot_landed = 0.0
    tot_cbm = 0.0

    for r in lines_rows:
        d = dict(r)
        photos = photo_resolver(d) if callable(photo_resolver) else {"photo_product_url": None, "photo_finish_url": None}
        qty = float(d["approved_qty"] if d["approved_qty"] is not None else d["requested_qty"])
        u_no = float(d["unit_cost"] or 0.0)
        u_iva = float(d.get("unit_cost_with_iva") or round(u_no * 1.16, 2))
        u_land = float(d["landed_unit_cost"] or u_no)
        l_no = round(qty * u_no, 2)
        l_iva = round(qty * u_iva, 2)
        l_land = round(qty * u_land, 2)
        cbm = round(float(d["cbm_total"] or 0.0), 4)
        min_q = max(1, int(d.get("min_order_qty") or 1))
        mult_q = max(1, int(d.get("order_multiple") or 1))
        mm_ok = qty >= min_q and (mult_q <= 1 or (int(round(qty)) % mult_q) == 0)

        tot_units += qty
        tot_no_iva += l_no
        tot_with_iva += l_iva
        tot_landed += l_land
        tot_cbm += cbm

        line_item = {
            **d,
            "name": d["product_name"],
            "photo_product_url": photos.get("photo_product_url"),
            "photo_finish_url": photos.get("photo_finish_url"),
            "final_qty": qty,
            "qty": qty,
            "line_cost_no_iva": l_no,
            "line_cost_with_iva": l_iva,
            "line_cost": l_land,
            "cost": l_land,
            "out_of_budget": bool(d["is_out_of_budget"]),
            "edited_by_compras": abs(float(d["requested_qty"]) - float(d["suggested_qty"])) > 0.001,
            "min_order_qty": min_q,
            "order_multiple": mult_q,
            "min_multiple_ok": mm_ok,
        }
        lines_out.append(line_item)

        sid = int(d["supplier_id"])
        if sid not in by_sup:
            origin = str(d.get("supplier_origin") or "nacional").strip().lower()
            def_fpct = float(
                params("default_freight_pct_importado" if origin == "importado" else "default_freight_pct_nacional")
                or (55.0 if origin == "importado" else 13.0)
            )
            fpct = float(d["freight_pct"]) if d["freight_pct"] is not None else def_fpct
            by_sup[sid] = {
                "supplier_id": sid,
                "supplier_name": d["supplier_name"],
                "origin": origin,
                "freight_pct": fpct,
                "container_cbm_capacity": float(d.get("container_cbm_capacity") or 68.0),
                "subtotal_no_iva": 0.0,
                "subtotal_with_iva": 0.0,
                "total_landed": 0.0,
                "total_cbm": 0.0,
                "total_units": 0.0,
                "max_prod_days": 0,
                "min_multiple_issues": 0,
                "mergeable_draft_po": merge_map.get(sid),
                "lines": [],
                "_sup_meta": d,
            }
        sg = by_sup[sid]
        sg["subtotal_no_iva"] += l_no
        sg["subtotal_with_iva"] += l_iva
        sg["total_landed"] += l_land
        sg["total_cbm"] += cbm
        sg["total_units"] += qty
        sg["max_prod_days"] = max(sg["max_prod_days"], int(d.get("production_days") or 0))
        if not mm_ok:
            sg["min_multiple_issues"] += 1
        sg["lines"].append(line_item)

    suppliers_out: List[Dict[str, Any]] = []
    for sid, sg in sorted(by_sup.items(), key=lambda kv: kv[1]["supplier_name"]):
        sub_no = round(sg["subtotal_no_iva"], 2)
        land = round(sg["total_landed"], 2)
        fpct = sg["freight_pct"]
        if sg["origin"] == "importado":
            merch = round(sub_no / (1.0 + fpct / 100.0), 2) if fpct > 0 else sub_no
            freight_amt = round(sub_no - merch, 2)
        else:
            freight_amt = round(max(0.0, land - sub_no), 2)
        cf = _compute_supplier_cashflow(
            sg["_sup_meta"],
            subtotal_no_iva=sub_no,
            freight_amount=freight_amt,
            max_prod_days=sg["max_prod_days"],
            as_of=as_of,
            params=params,
        )
        cbm_t = round(sg["total_cbm"], 2)
        cap_cbm = sg["container_cbm_capacity"]
        suppliers_out.append(
            {
                "supplier_id": sid,
                "supplier_name": sg["supplier_name"],
                "origin": sg["origin"],
                "freight_pct": fpct,
                "freight_amount": freight_amt,
                "subtotal_no_iva": sub_no,
                "subtotal_with_iva": round(sg["subtotal_with_iva"], 2),
                "total_landed": land,
                "total_cbm": cbm_t,
                "container_cbm_capacity": cap_cbm,
                "container_fill_pct": round((cbm_t / cap_cbm) * 100.0, 1) if cap_cbm > 0 else 0.0,
                "total_units": int(round(sg["total_units"])),
                "min_multiple_issues": sg["min_multiple_issues"],
                "payment_terms_label": cf["terms_label"],
                "cashflow": cf,
                "mergeable_draft_po": sg["mergeable_draft_po"],
                "lines": sg["lines"],
            }
        )

    prop_d["created_by"] = prop_d.get("submitted_by") or "Compras"
    prop_d["total_cost"] = round(tot_landed, 2)
    prop_d["total_units"] = int(round(tot_units))
    return {
        "proposal": prop_d,
        "suppliers": suppliers_out,
        "lines": lines_out,
        "total_cost_no_iva": round(tot_no_iva, 2),
        "total_cost_with_iva": round(tot_with_iva, 2),
        "total_cost": round(tot_landed, 2),
        "total_units": int(round(tot_units)),
        "total_cbm": round(tot_cbm, 2),
    }


def return_proposal_with_comment(
    conn: sqlite3.Connection,
    *,
    proposal_id: int,
    user: Dict[str, Any],
    password: Optional[str],
    comment: Optional[str],
) -> Dict[str, Any]:
    """Dirección devuelve una previsualización a Compras con comentario obligatorio (regresa líneas a 'seleccionado')."""
    auth_info = authorize_action(
        conn,
        user,
        "proposal_return",
        password=password,
        reason=comment,
    )
    prop = conn.execute("SELECT * FROM order_proposals WHERE id = ?", (int(proposal_id),)).fetchone()
    if not prop:
        raise SecurityError("Propuesta no encontrada.", status_code=404, code="not_found")
    if prop["status"] != "enviado":
        raise SecurityError(
            f"La propuesta #{proposal_id} no puede devolverse en estado '{prop['status']}'.",
            status_code=409,
            code="invalid_status",
        )

    now = now_iso()
    cur_prop = conn.execute(
        """
        UPDATE order_proposals
        SET status = 'devuelto', return_comment = ?, returned_by = ?, returned_at = ?,
            decided_by = ?, decided_at = ?, on_behalf_of = ?, decision_reason = ?
        WHERE id = ? AND status = 'enviado'
        """,
        (
            auth_info["reason"],
            user["username"],
            now,
            user["username"],
            now,
            auth_info["on_behalf_of"],
            auth_info["reason"],
            int(proposal_id),
        ),
    )
    if cur_prop.rowcount != 1:
        raise SecurityError(
            f"La propuesta #{proposal_id} ya fue procesada por otra solicitud.",
            status_code=409,
            code="already_decided",
        )
    conn.execute(
        "UPDATE order_proposal_lines SET line_status = 'devuelta', line_reason = ? WHERE proposal_id = ?",
        (auth_info["reason"], int(proposal_id)),
    )
    # Determinar destino seguro de líneas según tipo y estado de la sesión (Claude C8 y C9)
    sess = (
        conn.execute("SELECT id, kind, status, supplier_id FROM purchase_sessions WHERE id = ?", (int(prop["session_id"]),)).fetchone()
        if prop["session_id"]
        else None
    )
    if sess and sess["kind"] == "semanal" and sess["status"] == "cerrada":
        # Sesión semanal ya cerrada -> liberar bloqueo volviendo líneas a 'sugerido' con comentario
        conn.execute(
            """
            UPDATE purchase_session_lines
            SET state = 'sugerido', reason_text = ?, updated_by = ?, updated_at = ?, version = version + 1
            WHERE proposal_id = ? AND state = 'en_previsualizacion'
            """,
            (f"Devuelto por Dirección: {auth_info['reason']}", user["username"], now, int(proposal_id)),
        )
    elif sess and sess["kind"] == "canasta_importacion" and sess["status"] == "cerrada":
        other_open = conn.execute(
            """
            SELECT id FROM purchase_sessions
            WHERE kind = 'canasta_importacion' AND supplier_id = ? AND status = 'abierta' AND id <> ?
            LIMIT 1
            """,
            (int(sess["supplier_id"]), int(sess["id"])),
        ).fetchone()
        if other_open:
            target_bid = int(other_open["id"])
            ret_lines = conn.execute(
                "SELECT * FROM purchase_session_lines WHERE proposal_id = ? AND state = 'en_previsualizacion'",
                (int(proposal_id),),
            ).fetchall()
            for rl in ret_lines:
                conn.execute("DELETE FROM purchase_session_lines WHERE id = ?", (int(rl["id"]),))
                conn.execute(
                    """
                    INSERT INTO purchase_session_lines (
                        session_id, product_id, supplier_id, category, subcategory,
                        suggested_qty_snapshot, qty, qty_edited, qty_edited_by, qty_edited_at,
                        state, reason_code, reason_text,
                        unit_cost_no_iva, unit_cost_with_iva, landed_unit_cost, cbm_unit,
                        is_red_line, is_top_stockout, source_session_id, source_category,
                        updated_by, updated_at, version
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'seleccionado', '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                    ON CONFLICT(session_id, product_id) DO UPDATE SET
                        qty = excluded.qty, state = 'seleccionado', reason_text = excluded.reason_text,
                        updated_by = excluded.updated_by, updated_at = excluded.updated_at,
                        version = purchase_session_lines.version + 1
                    """,
                    (
                        target_bid,
                        int(rl["product_id"]),
                        int(rl["supplier_id"]),
                        rl["category"],
                        rl["subcategory"],
                        float(rl["suggested_qty_snapshot"]),
                        float(rl["qty"]),
                        int(rl["qty_edited"] or 0),
                        rl["qty_edited_by"],
                        rl["qty_edited_at"],
                        f"Devuelto por Dirección: {auth_info['reason']}",
                        float(rl["unit_cost_no_iva"]),
                        float(rl["unit_cost_with_iva"]),
                        float(rl["landed_unit_cost"]),
                        float(rl["cbm_unit"]),
                        int(rl["is_red_line"]),
                        int(rl["is_top_stockout"]),
                        rl["source_session_id"],
                        rl["source_category"],
                        user["username"],
                        now,
                    ),
                )
        else:
            conn.execute(
                "UPDATE purchase_sessions SET status = 'abierta', closed_by = NULL, closed_at = NULL, version = version + 1 WHERE id = ?",
                (int(sess["id"]),),
            )
            conn.execute(
                """
                UPDATE purchase_session_lines
                SET state = 'seleccionado', reason_text = ?, updated_by = ?, updated_at = ?, version = version + 1
                WHERE proposal_id = ? AND state = 'en_previsualizacion'
                """,
                (f"Devuelto por Dirección: {auth_info['reason']}", user["username"], now, int(proposal_id)),
            )
    else:
        conn.execute(
            """
            UPDATE purchase_session_lines
            SET state = 'seleccionado', reason_text = ?, updated_by = ?, updated_at = ?, version = version + 1
            WHERE proposal_id = ? AND state = 'en_previsualizacion'
            """,
            (f"Devuelto por Dirección: {auth_info['reason']}", user["username"], now, int(proposal_id)),
        )

    record_audit(
        conn,
        user=user,
        entity_type="order_proposal",
        entity_id=int(proposal_id),
        field_name="status",
        old_value="enviado",
        new_value="devuelto",
        reason=auth_info["reason"],
        on_behalf_of=auth_info["on_behalf_of"],
    )
    return {
        "ok": True,
        "proposal": {
            "id": int(proposal_id),
            "status": "devuelto",
            "return_comment": auth_info["reason"],
            "returned_by": user["username"],
            "returned_at": now,
        },
    }


def close_session(
    conn: sqlite3.Connection,
    *,
    session_id: int,
    user: Dict[str, Any],
) -> Dict[str, Any]:
    """Cierra la sesión semanal, valida que no queden seleccionadas sin enviar, guarda resumen y aprendizaje."""
    authorize_action(conn, user, "purchase_session_manage", reason=f"Cierre de sesión #{session_id}")
    sess = conn.execute("SELECT * FROM purchase_sessions WHERE id = ?", (int(session_id),)).fetchone()
    if not sess:
        raise SecurityError(f"Sesión #{session_id} no encontrada.", status_code=404, code="not_found")
    if sess["status"] == "cerrada":
        raise SecurityError("Esta sesión ya se encuentra cerrada.", status_code=409, code="already_closed")
    if sess["kind"] != "semanal":
        raise ValidationSecurityError("Usa el cierre de canasta de importación para canastas.")

    unsent_cnt = int(
        conn.execute(
            "SELECT COUNT(*) FROM purchase_session_lines WHERE session_id = ? AND state = 'seleccionado'",
            (int(session_id),),
        ).fetchone()[0]
    )
    if unsent_cnt > 0:
        raise ValidationSecurityError(
            f"Hay {unsent_cnt} línea(s) en estado 'Seleccionado' sin enviar a previsualización. Envíalas o deselecciónalas antes de cerrar la sesión."
        )

    now = now_iso()
    cat = sess["category"] or ""
    bc_row = conn.execute("SELECT computed_at FROM budget_cache WHERE category = ?", (cat,)).fetchone() if cat else None
    bc_computed_at = str(bc_row["computed_at"]) if (bc_row and bc_row["computed_at"]) else ""

    rows = conn.execute(
        """
        SELECT psl.*, s.name AS supplier_name,
               op.status AS proposal_status,
               opl.line_status AS proposal_line_status,
               po.status AS po_status,
               po.created_at AS po_created_at
        FROM purchase_session_lines psl
        JOIN suppliers s ON s.id = psl.supplier_id
        LEFT JOIN order_proposals op ON op.id = psl.proposal_id
        LEFT JOIN order_proposal_lines opl ON opl.id = psl.proposal_line_id
        LEFT JOIN purchase_orders po ON po.id = psl.po_id
        WHERE psl.session_id = ?
        """,
        (int(session_id),),
    ).fetchall()

    bought_count = 0
    basket_count = 0
    postponed_count = 0
    discarded_count = 0
    covered_count = 0
    undecided_red_count = 0
    uncommitted_bought_landed = 0.0
    by_sup_summary: Dict[int, Dict[str, Any]] = {}
    learn_by_sup: Dict[int, Dict[str, Any]] = {}

    for r in rows:
        st = r["state"]
        sid = int(r["supplier_id"])
        sname = r["supplier_name"]
        sug_pos = float(r["suggested_qty_snapshot"] or 0.0) > 0

        if sid not in learn_by_sup:
            learn_by_sup[sid] = {
                "supplier_id": sid,
                "supplier_name": sname,
                "suggested": 0,
                "accepted": 0,
                "modified": 0,
                "postponed": 0,
                "discarded": 0,
                "reasons": defaultdict(int),
            }
        ls = learn_by_sup[sid]
        if sug_pos:
            ls["suggested"] += 1

        if st in PURCHASED_STATES:
            bought_count += 1
            if sug_pos:
                ls["accepted"] += 1
                if int(r["qty_edited"] or 0) == 1:
                    ls["modified"] += 1
            acc = by_sup_summary.setdefault(
                sid,
                {"supplier_id": sid, "supplier_name": sname, "lines_count": 0, "subtotal_no_iva": 0.0, "total_landed": 0.0},
            )
            line_sub_no = float(r["qty"] or 0.0) * float(r["unit_cost_no_iva"] or 0.0)
            line_landed = float(r["qty"] or 0.0) * float(r["landed_unit_cost"] or 0.0)
            acc["lines_count"] += 1
            acc["subtotal_no_iva"] += line_sub_no
            acc["total_landed"] += line_landed

            in_other_pending = (
                st == "en_previsualizacion"
                and r["proposal_status"] == "enviado"
                and (r["proposal_line_status"] or "pendiente") == "pendiente"
            )
            in_committed_po = bool(
                r["po_id"]
                and r["po_status"] in ("draft", "open", "partial")
                and bc_computed_at
                and (not r["po_created_at"] or str(r["po_created_at"]) <= bc_computed_at)
            )
            if not in_other_pending and not in_committed_po:
                uncommitted_bought_landed += line_landed
        elif st == "ya_cubierto" and r["reason_code"] == "en_canasta_importacion":
            basket_count += 1
            if sug_pos:
                ls["accepted"] += 1
                if int(r["qty_edited"] or 0) == 1:
                    ls["modified"] += 1
        elif st == "pospuesto":
            postponed_count += 1
            ls["postponed"] += 1
        elif st == "descartado":
            discarded_count += 1
            ls["discarded"] += 1
            if r["reason_code"]:
                ls["reasons"][r["reason_code"]] += 1
        elif st == "ya_cubierto":
            covered_count += 1
        elif st == "sugerido" and int(r["is_red_line"] or 0) == 1:
            undecided_red_count += 1

    totals = compute_session_totals(conn, int(session_id))
    bought_landed = round(sum(v["total_landed"] for v in by_sup_summary.values()), 2)
    remaining_budget = round(
        float(totals["budget_gross_cap"]) - float(totals["committed_cost"]) - round(uncommitted_bought_landed, 2),
        2,
    )

    summary = {
        "session_id": int(session_id),
        "category": sess["category"],
        "closed_at": now,
        "closed_by": user["username"],
        "lines_bought": bought_count,
        "lines_import_basket": basket_count,
        "lines_postponed": postponed_count,
        "lines_discarded": discarded_count,
        "lines_already_covered": covered_count,
        "undecided_red_lines": undecided_red_count,
        "by_supplier": [
            {
                **v,
                "subtotal_no_iva": round(v["subtotal_no_iva"], 2),
                "total_landed": round(v["total_landed"], 2),
            }
            for v in sorted(by_sup_summary.values(), key=lambda x: x["supplier_name"])
        ],
        "budget_gross_cap": totals["budget_gross_cap"],
        "committed_cost": totals["committed_cost"],
        "session_bought_landed": bought_landed,
        "remaining_budget": remaining_budget,
    }

    # Guardar histórico de aprendizaje (Sec. 10)
    for sid, ls in learn_by_sup.items():
        if ls["suggested"] <= 0 and ls["discarded"] <= 0 and ls["postponed"] <= 0:
            continue
        acc_pct = round((ls["accepted"] / ls["suggested"]) * 100.0, 1) if ls["suggested"] > 0 else 0.0
        mod_pct = round((ls["modified"] / ls["accepted"]) * 100.0, 1) if ls["accepted"] > 0 else 0.0
        conn.execute(
            """
            INSERT INTO purchase_session_learning (
                session_id, category, supplier_id, supplier_name,
                suggested_lines_count, accepted_lines_count, modified_qty_lines_count,
                postponed_lines_count, discarded_lines_count,
                accepted_pct, modified_pct, discard_reasons_json, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(session_id),
                sess["category"] or "",
                sid,
                ls["supplier_name"],
                ls["suggested"],
                ls["accepted"],
                ls["modified"],
                ls["postponed"],
                ls["discarded"],
                acc_pct,
                mod_pct,
                json.dumps(dict(ls["reasons"]), ensure_ascii=False),
                now,
            ),
        )

    conn.execute(
        """
        UPDATE purchase_sessions
        SET status = 'cerrada', closed_by = ?, closed_at = ?,
            close_summary_json = ?, version = version + 1
        WHERE id = ?
        """,
        (user["username"], now, json.dumps(summary, ensure_ascii=False), int(session_id)),
    )
    record_audit(
        conn,
        user=user,
        entity_type="purchase_session",
        entity_id=int(session_id),
        field_name="session_close",
        old_value="abierta",
        new_value="cerrada",
        reason=f"Cierre sesión {sess['category']}: {bought_count} compradas, {postponed_count} pospuestas, {discarded_count} descartadas, {undecided_red_count} rojas pendientes",
    )
    return {"ok": True, "summary": summary}


def list_pending_red_decisions(conn: sqlite3.Connection, *, category: Optional[str] = None) -> List[Dict[str, Any]]:
    """Tablero 'Pendientes de decisión': líneas rojas que quedaron sin decisión al cerrar sesión."""
    sql = """
        SELECT psl.*, ps.scheduled_date, ps.closed_at, ps.closed_by,
               p.sku, p.name AS product_name, s.name AS supplier_name
        FROM purchase_session_lines psl
        JOIN purchase_sessions ps ON ps.id = psl.session_id
        JOIN products p ON p.id = psl.product_id
        JOIN suppliers s ON s.id = psl.supplier_id
        WHERE ps.kind = 'semanal' AND ps.status = 'cerrada'
          AND psl.is_red_line = 1 AND psl.state = 'sugerido'
          AND psl.pending_resolved_at IS NULL
    """
    args: List[Any] = []
    if category:
        sql += " AND psl.category = ?"
        args.append(category)
    sql += " ORDER BY psl.is_top_stockout DESC, ps.closed_at DESC, p.name ASC"
    return rows_to_dicts(conn.execute(sql, args).fetchall())


def resolve_pending_red_decision(
    conn: sqlite3.Connection,
    *,
    line_id: int,
    decision: str,
    reason_code: str,
    reason_text: str,
    review_date: Optional[str],
    user: Dict[str, Any],
) -> Dict[str, Any]:
    """Resuelve una línea roja del tablero 'Pendientes de decisión' (posponer o descartar con motivo)."""
    authorize_action(conn, user, "purchase_session_manage", reason="Resolución de pendiente de decisión")
    line = conn.execute(
        """
        SELECT psl.*, ps.kind AS session_kind, ps.status AS session_status
        FROM purchase_session_lines psl
        JOIN purchase_sessions ps ON ps.id = psl.session_id
        WHERE psl.id = ?
        """,
        (int(line_id),),
    ).fetchone()
    if not line:
        raise SecurityError("Línea pendiente no encontrada.", status_code=404, code="not_found")
    if (
        line["session_kind"] != "semanal"
        or line["session_status"] != "cerrada"
        or int(line["is_red_line"] or 0) != 1
        or line["state"] != "sugerido"
        or line["pending_resolved_at"] is not None
    ):
        raise SecurityError(
            "Esta línea no es una pendiente de decisión activa de una sesión cerrada.",
            status_code=409,
            code="not_pending_decision",
        )
    dec = str(decision or "").strip().lower()
    if dec not in ("pospuesto", "descartado"):
        raise ValidationSecurityError("Decisión inválida: usa 'pospuesto' o 'descartado'.")
    params = load_param_resolver(conn)
    valid_reasons = _get_discard_reasons(params)
    if dec == "pospuesto" and (not review_date or not parse_date(str(review_date))):
        raise ValidationSecurityError("Indica una fecha de revisión válida para posponer.")
    if dec == "descartado":
        if not reason_code or (valid_reasons and reason_code not in valid_reasons):
            raise ValidationSecurityError(f"Motivo inválido. Opciones: {', '.join(valid_reasons)}")
        if reason_code == "otro" and not reason_text.strip():
            raise ValidationSecurityError("Indica el detalle cuando el motivo es 'otro'.")

    now = now_iso()
    conn.execute(
        """
        UPDATE purchase_session_lines
        SET state = ?, reason_code = ?, reason_text = ?, review_date = ?,
            pending_resolved_at = ?, pending_resolved_by = ?,
            updated_by = ?, updated_at = ?, version = version + 1
        WHERE id = ?
        """,
        (
            dec,
            reason_code or "",
            reason_text or "",
            str(review_date) if dec == "pospuesto" else None,
            now,
            user["username"],
            user["username"],
            now,
            int(line_id),
        ),
    )
    record_audit(
        conn,
        user=user,
        entity_type="purchase_session_line",
        entity_id=int(line_id),
        product_id=int(line["product_id"]),
        field_name="pending_red_decision",
        old_value="sugerido",
        new_value=dec,
        reason=f"{reason_code}: {reason_text}".strip(": ") or dec,
    )
    return {"ok": True, "line_id": int(line_id), "state": dec}


# ---------------------------------------------------------------------------
# Canasta de Importación (Sec. 8 — Hangkai, G&C, ADS — Criterio f)
# ---------------------------------------------------------------------------

def list_import_baskets(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """Lista todos los proveedores de importación con su canasta abierta, CBM acumulado y pagos."""
    params = load_param_resolver(conn)
    as_of = get_as_of_date(conn)
    suppliers = rows_to_dicts(
        conn.execute("SELECT * FROM suppliers WHERE origin = 'importado' AND active = 1 ORDER BY name").fetchall()
    )
    open_baskets = {
        int(r["supplier_id"]): dict(r)
        for r in conn.execute(
            "SELECT * FROM purchase_sessions WHERE kind = 'canasta_importacion' AND status = 'abierta'"
        ).fetchall()
    }
    out: List[Dict[str, Any]] = []
    for sup in suppliers:
        sid = int(sup["id"])
        basket = open_baskets.get(sid)
        lines: List[Dict[str, Any]] = []
        if basket:
            lines = rows_to_dicts(
                conn.execute(
                    """
                    SELECT psl.*, p.sku, p.name AS product_name, p.min_order_qty,
                           p.order_multiple, p.production_days
                    FROM purchase_session_lines psl
                    JOIN products p ON p.id = psl.product_id
                    WHERE psl.session_id = ? AND psl.state = 'seleccionado'
                    ORDER BY psl.source_category, p.name
                    """,
                    (int(basket["id"]),),
                ).fetchall()
            )
        tot_cbm = round(sum(float(l["qty"]) * float(l["cbm_unit"] or 0.0) for l in lines), 2)
        tot_no_iva = round(sum(float(l["qty"]) * float(l["unit_cost_no_iva"] or 0.0) for l in lines), 2)
        tot_with_iva = round(sum(float(l["qty"]) * float(l["unit_cost_with_iva"] or 0.0) for l in lines), 2)
        tot_units = int(round(sum(float(l["qty"] or 0.0) for l in lines)))
        max_prod = max((int(l.get("production_days") or 0) for l in lines), default=int(sup.get("production_days_backup") or 45))
        cap_cbm = float(sup.get("container_cbm_capacity") or 68.0)
        fpct = float(sup["freight_pct"]) if sup.get("freight_pct") is not None else float(params("default_freight_pct_importado") or 55.0)
        merch = round(tot_no_iva / (1.0 + fpct / 100.0), 2) if fpct > 0 else tot_no_iva
        freight_amt = round(tot_no_iva - merch, 2)
        cf = _compute_supplier_cashflow(
            sup,
            subtotal_no_iva=tot_no_iva,
            freight_amount=freight_amt,
            max_prod_days=max_prod,
            as_of=as_of,
            params=params,
        )
        categories = sorted({str(l.get("source_category") or l.get("category") or "") for l in lines if (l.get("source_category") or l.get("category"))})
        out.append(
            {
                "supplier_id": sid,
                "supplier_name": sup["name"],
                "basket_id": int(basket["id"]) if basket else None,
                "status": basket["status"] if basket else "sin_abrir",
                "lines_count": len(lines),
                "total_units": tot_units,
                "total_cbm": tot_cbm,
                "container_cbm_capacity": cap_cbm,
                "container_fill_pct": round((tot_cbm / cap_cbm) * 100.0, 1) if cap_cbm > 0 else 0.0,
                "subtotal_no_iva": tot_no_iva,
                "subtotal_with_iva": tot_with_iva,
                "freight_pct": fpct,
                "freight_amount": freight_amt,
                "categories": categories,
                "payment_terms_label": cf["terms_label"],
                "cashflow": cf,
                "lines": [
                    {
                        **l,
                        "line_cost_no_iva": round(float(l["qty"]) * float(l["unit_cost_no_iva"] or 0.0), 2),
                        "line_cost_with_iva": round(float(l["qty"]) * float(l["unit_cost_with_iva"] or 0.0), 2),
                        "line_cbm": round(float(l["qty"]) * float(l["cbm_unit"] or 0.0), 4),
                    }
                    for l in lines
                ],
            }
        )
    return out


def remove_import_basket_line(
    conn: sqlite3.Connection,
    *,
    supplier_id: int,
    line_id: int,
    user: Dict[str, Any],
) -> Dict[str, Any]:
    """Quita una línea de la canasta abierta de importación y libera el producto para sesiones semanales."""
    authorize_action(conn, user, "purchase_session_manage", reason="Quitar línea de canasta de importación")
    row = conn.execute(
        """
        SELECT psl.*, ps.supplier_id AS basket_supplier_id, ps.status AS basket_status
        FROM purchase_session_lines psl
        JOIN purchase_sessions ps ON ps.id = psl.session_id
        WHERE psl.id = ? AND ps.kind = 'canasta_importacion' AND ps.supplier_id = ?
        """,
        (int(line_id), int(supplier_id)),
    ).fetchone()
    if not row:
        raise SecurityError("Línea no encontrada en la canasta.", status_code=404, code="not_found")
    if row["basket_status"] != "abierta" or row["state"] != "seleccionado":
        raise SecurityError("La línea no puede retirarse porque la canasta ya fue enviada o cerrada.", status_code=409, code="line_locked")

    now = now_iso()
    conn.execute("DELETE FROM purchase_session_lines WHERE id = ?", (int(line_id),))
    if row["source_session_id"]:
        conn.execute(
            """
            UPDATE purchase_session_lines
            SET state = 'sugerido', reason_code = '', reason_text = '',
                updated_by = ?, updated_at = ?, version = version + 1
            WHERE session_id = ? AND product_id = ? AND reason_code = 'en_canasta_importacion'
            """,
            (user["username"], now, int(row["source_session_id"]), int(row["product_id"])),
        )
    record_audit(
        conn,
        user=user,
        entity_type="purchase_session_line",
        entity_id=int(line_id),
        product_id=int(row["product_id"]),
        field_name="import_basket_remove",
        old_value=f"canasta#{row['session_id']}",
        new_value="removido",
        reason="Línea retirada de canasta de importación",
    )
    return {"ok": True, "baskets": list_import_baskets(conn)}


def close_import_basket_to_preview(
    conn: sqlite3.Connection,
    *,
    supplier_id: int,
    user: Dict[str, Any],
    password: Optional[str],
    reason: Optional[str],
) -> Dict[str, Any]:
    """Cierra la canasta de importación del proveedor y la envía a previsualización de Dirección (Criterio f)."""
    auth_info = authorize_action(
        conn,
        user,
        "import_basket_close",
        password=password,
        reason=reason,
    )
    basket = conn.execute(
        """
        SELECT * FROM purchase_sessions
        WHERE kind = 'canasta_importacion' AND supplier_id = ? AND status = 'abierta'
        LIMIT 1
        """,
        (int(supplier_id),),
    ).fetchone()
    if not basket:
        raise SecurityError("No hay una canasta abierta para este proveedor.", status_code=404, code="not_found")

    basket_id = int(basket["id"])
    res = send_session_to_preview(
        conn,
        session_id=basket_id,
        user=user,
        notes=auth_info["reason"] or "Cierre de canasta de importación para aprobación",
    )
    now = now_iso()
    conn.execute(
        """
        UPDATE purchase_sessions
        SET status = 'cerrada', closed_by = ?, closed_at = ?, version = version + 1
        WHERE id = ?
        """,
        (user["username"], now, basket_id),
    )
    record_audit(
        conn,
        user=user,
        entity_type="purchase_session",
        entity_id=basket_id,
        field_name="import_basket_close",
        old_value="abierta",
        new_value=f"cerrada->propuesta#{res['proposal_id']}",
        reason=auth_info["reason"],
        on_behalf_of=auth_info["on_behalf_of"],
    )
    return res
