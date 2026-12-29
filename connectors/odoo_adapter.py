"""Adaptador desacoplado de Odoo 19 en modo sandbox local (Decisión D4).

En modo sandbox:
- CERO llamadas de red a Odoo o SMueblería.
- Toda escritura aprobada (RFQ borrador, reglas de lista de precios, traslados
  internos, poner en piso / pasar a bodega, cancelar / reprogramar OC, alta de producto)
  se persiste localmente en `sandbox_odoo_documents` y refleja sus efectos en SQLite.
- La interfaz está diseñada para conectar a Odoo 19 al final sin cambiar las rutas ni motores.
"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

from db import now_iso, today_iso


class OdooAdapter:
    """Interfaz limpia para operaciones hacia Odoo 19 (por defecto en modo sandbox local)."""

    def __init__(self, mode: str = "sandbox"):
        self.mode = mode  # "sandbox" | "odoo19" (requiere credenciales completas + ODOO_WRITE_ENABLED=1)

    def _get_env_readiness(self) -> Dict[str, Any]:
        req = ("ODOO_URL", "ODOO_DB", "ODOO_USER", "ODOO_API_KEY")
        missing = [k for k in req if not os.getenv(k, "").strip()]
        write_enabled = os.getenv("ODOO_WRITE_ENABLED", "0").strip().lower() in ("1", "true", "yes", "si")
        return {
            "configured": len(missing) == 0,
            "missing_vars": missing,
            "write_enabled": write_enabled,
            "ready_for_live_write": len(missing) == 0 and write_enabled,
        }

    def get_status(self, conn: Optional[sqlite3.Connection] = None) -> Dict[str, Any]:
        doc_count = 0
        last_doc_at = None
        outbox_count = 0
        if conn is not None:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt, MAX(created_at) AS last_at FROM sandbox_odoo_documents"
            ).fetchone()
            if row:
                doc_count = int(row["cnt"] or 0)
                last_doc_at = row["last_at"]
            try:
                ob = conn.execute("SELECT COUNT(*) AS cnt FROM odoo_outbox").fetchone()
                if ob:
                    outbox_count = int(ob["cnt"] or 0)
            except sqlite3.OperationalError:
                outbox_count = 0
        env_info = self._get_env_readiness()
        # Honestidad técnica (D4): este adaptador opera estrictamente en sandbox local hasta habilitar escritor verificado de Odoo 19.
        if env_info["missing_vars"]:
            label = (
                "Modo sandbox local (faltan "
                + ", ".join(env_info["missing_vars"])
                + " para Odoo 19; escritura real deshabilitada)"
            )
        else:
            label = "Modo sandbox local (credenciales detectadas para solo lectura; escritura real en Odoo 19 deshabilitada)"
        return {
            "mode": "sandbox",
            "is_sandbox": True,
            "target_version": "Odoo 19",
            "connected_to_live_odoo": False,
            "live_writer_implemented": False,
            "configured": env_info["configured"],
            "write_enabled": False,
            "missing_vars": env_info["missing_vars"],
            "sandbox_documents_count": doc_count,
            "outbox_count": outbox_count,
            "last_sandbox_write_at": last_doc_at,
            "label": label,
        }

    def _record_outbox(
        self,
        conn: sqlite3.Connection,
        *,
        idempotency_key: str,
        operation: str,
        po_id: Optional[int],
        proposal_id: Optional[int],
        supplier_id: Optional[int],
        payload: Dict[str, Any],
        created_by: str,
    ) -> None:
        """Registra en `odoo_outbox` la operación idempotente lista para sincronización con Odoo 19."""
        now_ts = now_iso()
        try:
            conn.execute(
                """
                INSERT OR IGNORE INTO odoo_outbox (
                    idempotency_key, operation, po_id, proposal_id, supplier_id,
                    payload_json, status, created_by, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'sandbox_local', ?, ?, ?)
                """,
                (
                    idempotency_key,
                    operation,
                    po_id,
                    proposal_id,
                    supplier_id,
                    json.dumps(payload, ensure_ascii=False),
                    created_by,
                    now_ts,
                    now_ts,
                ),
            )
        except sqlite3.OperationalError:
            pass

    def odoo_dry_run_match(
        self,
        conn: sqlite3.Connection,
        *,
        product_ids: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        """Verificación 100% SOLO LECTURA contra Odoo 19 de empate exacto de SKUs y proveedores."""
        from connectors.odoo_readonly import OdooReadOnlyClient

        client = OdooReadOnlyClient()
        if not client.is_configured():
            st = client.get_status()
            return {
                "ok": False,
                "configured": False,
                "missing_vars": st.get("missing_vars", []),
                "matched_skus": 0,
                "missing_skus": [],
                "ambiguous_skus": [],
                "missing_suppliers": [],
                "message": st.get("message", "Odoo 19 sin credenciales completas."),
            }

        requested_ids = [int(pid) for pid in (product_ids or [])]
        if requested_ids:
            placeholders = ",".join("?" for _ in requested_ids)
            prods = conn.execute(
                f"SELECT id, sku, supplier_id FROM products WHERE id IN ({placeholders})",
                tuple(requested_ids),
            ).fetchall()
        else:
            prods = conn.execute(
                "SELECT id, sku, supplier_id FROM products WHERE archived = 0 AND LOWER(COALESCE(category, '')) NOT IN ('telas', 'tela')"
            ).fetchall()
        found_prod_ids = {int(p["id"]) for p in prods}
        missing_product_ids = sorted({pid for pid in requested_ids if pid not in found_prod_ids})

        products_without_sku = [
            int(p["id"]) for p in prods if not str(p["sku"] or "").strip()
        ]
        skus = sorted({str(p["sku"] or "").strip() for p in prods if str(p["sku"] or "").strip()})
        odoo_prods: List[Dict[str, Any]] = []
        batch_size = 500
        for i in range(0, len(skus), batch_size):
            chunk = skus[i : i + batch_size]
            odoo_prods.extend(
                client.search_read(
                    "product.product",
                    domain=[["default_code", "in", chunk]],
                    fields=["id", "default_code", "name"],
                    limit=max(len(chunk) * 2, 100),
                )
            )
        by_code: Dict[str, List[Dict[str, Any]]] = {}
        for op in odoo_prods:
            code = str(op.get("default_code") or "").strip()
            if code:
                by_code.setdefault(code, []).append(op)

        missing_skus = [s for s in skus if s not in by_code]
        ambiguous_skus = [s for s in skus if len(by_code.get(s, [])) > 1]
        matched_skus = len(skus) - len(missing_skus) - len(ambiguous_skus)

        products_without_supplier = [
            int(p["id"]) for p in prods if p["supplier_id"] is None
        ]
        sup_ids = sorted({int(p["supplier_id"]) for p in prods if p["supplier_id"] is not None})
        missing_suppliers: List[Dict[str, Any]] = []
        unverified_remote_suppliers: List[Dict[str, Any]] = []
        if sup_ids:
            ph = ",".join("?" for _ in sup_ids)
            sup_rows = conn.execute(
                f"SELECT id, name, odoo_partner_id FROM suppliers WHERE id IN ({ph})",
                tuple(sup_ids),
            ).fetchall()
            found_local_sup_ids = {int(sr["id"]) for sr in sup_rows}
            for sid in sup_ids:
                if sid not in found_local_sup_ids:
                    missing_suppliers.append({"supplier_id": sid, "name": "", "reason": "supplier_not_found_in_local_db"})
            local_partner_rows = []
            for sr in sup_rows:
                if not sr["odoo_partner_id"]:
                    missing_suppliers.append({"supplier_id": int(sr["id"]), "name": sr["name"], "reason": "missing_local_odoo_partner_id"})
                else:
                    local_partner_rows.append(sr)
            partner_ids = sorted({int(sr["odoo_partner_id"]) for sr in local_partner_rows})
            found_partner_ids: set[int] = set()
            for i in range(0, len(partner_ids), batch_size):
                pchunk = partner_ids[i : i + batch_size]
                remote_partners = client.search_read(
                    "res.partner",
                    domain=[["id", "in", pchunk]],
                    fields=["id", "name"],
                    limit=max(len(pchunk) * 2, 100),
                )
                for rp in remote_partners:
                    if rp.get("id") is not None:
                        found_partner_ids.add(int(rp["id"]))
            for sr in local_partner_rows:
                if int(sr["odoo_partner_id"]) not in found_partner_ids:
                    unverified_remote_suppliers.append(
                        {
                            "supplier_id": int(sr["id"]),
                            "name": sr["name"],
                            "odoo_partner_id": int(sr["odoo_partner_id"]),
                            "reason": "not_found_in_odoo_res_partner",
                        }
                    )

        ready = (
            len(prods) > 0
            and len(missing_product_ids) == 0
            and len(products_without_sku) == 0
            and len(products_without_supplier) == 0
            and len(missing_skus) == 0
            and len(ambiguous_skus) == 0
            and len(missing_suppliers) == 0
            and len(unverified_remote_suppliers) == 0
        )
        return {
            "ok": ready,
            "configured": True,
            "total_products_checked": len(prods),
            "missing_product_ids": missing_product_ids[:50],
            "products_without_sku": products_without_sku[:50],
            "products_without_supplier": products_without_supplier[:50],
            "total_skus_checked": len(skus),
            "matched_skus": matched_skus,
            "missing_skus": missing_skus[:50],
            "ambiguous_skus": ambiguous_skus[:50],
            "missing_suppliers": missing_suppliers,
            "unverified_remote_suppliers": unverified_remote_suppliers,
            "message": (
                "100% de productos, SKUs y proveedores verificados en Odoo 19 (solo lectura)."
                if ready
                else "Faltan empates exactos verificados en Odoo 19 (SKUs vacíos/faltantes/ambiguos o proveedores faltantes/sin verificar en res.partner)."
            ),
        }

    def _next_ref(self, conn: sqlite3.Connection, prefix: str) -> str:
        full_prefix = f"SANDBOX-{prefix}-"
        start_idx = len(full_prefix) + 1
        row_doc = conn.execute(
            """
            SELECT COALESCE(MAX(CAST(SUBSTR(external_ref, ?) AS INTEGER)), 0) AS max_seq
            FROM sandbox_odoo_documents
            WHERE external_ref LIKE ?
            """,
            (start_idx, f"{full_prefix}%"),
        ).fetchone()
        max_seq = int(row_doc["max_seq"] or 0) if row_doc else 0
        if prefix == "RFQ":
            row_po = conn.execute(
                """
                SELECT COALESCE(MAX(CAST(SUBSTR(po_number, ?) AS INTEGER)), 0) AS max_seq
                FROM purchase_orders
                WHERE po_number LIKE ?
                """,
                (start_idx, f"{full_prefix}%"),
            ).fetchone()
            if row_po:
                max_seq = max(max_seq, int(row_po["max_seq"] or 0))
        return f"{full_prefix}{max_seq + 1:04d}"

    def _log_sandbox_doc(
        self,
        conn: sqlite3.Connection,
        *,
        doc_type: str,
        prefix: str,
        summary: str,
        payload: Dict[str, Any],
        created_by: str,
        on_behalf_of: Optional[str] = None,
        status: str = "sandbox_created",
    ) -> Dict[str, Any]:
        ref = self._next_ref(conn, prefix)
        created_at = now_iso()
        cur = conn.execute(
            """
            INSERT INTO sandbox_odoo_documents (
                doc_type, external_ref, status, summary, payload_json,
                created_by, on_behalf_of, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                doc_type,
                ref,
                status,
                summary,
                json.dumps(payload, ensure_ascii=False),
                created_by,
                on_behalf_of,
                created_at,
            ),
        )
        return {
            "id": int(cur.lastrowid),
            "doc_type": doc_type,
            "external_ref": ref,
            "status": status,
            "summary": summary,
            "mode": self.mode,
            "created_at": created_at,
        }

    # ------------------------------------------------------------------
    # 10.1 Órdenes de compra / Solicitud de cotización en borrador (RFQ)
    # ------------------------------------------------------------------

    def create_draft_rfqs(
        self,
        conn: sqlite3.Connection,
        *,
        proposal_id: int,
        approved_lines: List[Dict[str, Any]],
        created_by: str,
        on_behalf_of: Optional[str] = None,
        po_status: str = "open",
        session_id: Optional[int] = None,
        category: str = "",
        cut_window_days_by_supplier: Optional[Dict[int, int]] = None,
        merge_targets_by_supplier: Optional[Dict[int, int]] = None,
    ) -> List[Dict[str, Any]]:
        """Crea 1 RFQ borrador por proveedor (o fusiona en una OC borrador dentro de la ventana de corte)."""
        by_supplier: Dict[int, List[Dict[str, Any]]] = {}
        for line in approved_lines:
            qty = float(line.get("approved_qty") or 0)
            if qty <= 0:
                continue
            by_supplier.setdefault(int(line["supplier_id"]), []).append(line)

        created_docs: List[Dict[str, Any]] = []
        today = today_iso()
        base_dt = datetime.strptime(today, "%Y-%m-%d")
        cut_map = cut_window_days_by_supplier or {}
        merge_map = merge_targets_by_supplier or {}

        for supplier_id, lines in by_supplier.items():
            # Si Dirección autorizó fusionar en una OC en borrador existente del mismo proveedor
            target_po_id = merge_map.get(supplier_id)
            if target_po_id:
                merged_doc = self.merge_into_draft_rfq(
                    conn,
                    target_po_id=int(target_po_id),
                    proposal_id=proposal_id,
                    approved_lines=lines,
                    created_by=created_by,
                    on_behalf_of=on_behalf_of,
                    session_id=session_id,
                    category=category,
                )
                if merged_doc is not None:
                    created_docs.append(merged_doc)
                    continue

            sup = conn.execute("SELECT * FROM suppliers WHERE id = ?", (supplier_id,)).fetchone()
            sup_name = sup["name"] if sup else f"Proveedor #{supplier_id}"
            lead_days = int(
                round(
                    sup["measured_lead_time_days"]
                    if (sup and sup["measured_lead_time_days"])
                    else (
                        max((int(l.get("production_days") or 30) for l in lines), default=30)
                        + int((sup["freight_days"] if sup and sup["freight_days"] is not None else 15))
                    )
                )
            )
            promised_date = (base_dt + timedelta(days=lead_days)).strftime("%Y-%m-%d")
            win_days = max(0, int(cut_map.get(supplier_id, 7)))
            cut_until = (base_dt + timedelta(days=win_days)).strftime("%Y-%m-%d")
            payload = {
                "proposal_id": proposal_id,
                "session_id": session_id,
                "category": category,
                "supplier_id": supplier_id,
                "supplier_name": sup_name,
                "order_date": today,
                "promised_date": promised_date,
                "cut_window_until": cut_until,
                "po_status": po_status,
                "lines": [
                    {
                        "product_id": l["product_id"],
                        "sku": l.get("sku"),
                        "qty": float(l["approved_qty"]),
                        "unit_cost": float(l["unit_cost"]),
                        "for_exhibition": bool(l.get("is_exhibition_line")),
                        "target_store_id": l.get("target_store_id"),
                    }
                    for l in lines
                ],
            }
            cat_suffix = f" · {category}" if category else ""
            sess_suffix = f" · Sesión #{session_id}" if session_id else ""
            doc = self._log_sandbox_doc(
                conn,
                doc_type="rfq_draft",
                prefix="RFQ",
                summary=f"Solicitud de cotización borrador para {sup_name}{cat_suffix}{sess_suffix} ({len(lines)} líneas, llegada est. {promised_date})",
                payload=payload,
                created_by=created_by,
                on_behalf_of=on_behalf_of,
            )
            rfq_ref = doc["external_ref"]
            effective_status = po_status if po_status in ("draft", "open") else "open"
            now_ts = now_iso()

            # Crear OC en tabla local `purchase_orders` para que se refleje como "por llegar"
            po_cur = conn.execute(
                """
                INSERT INTO purchase_orders (
                    po_number, supplier_id, order_date, original_promised_date,
                    current_promised_date, status, is_for_customer_order,
                    odoo_rfq_ref, po_origin_env, cut_window_until, session_id, category,
                    notes, created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rfq_ref,
                    supplier_id,
                    today,
                    promised_date,
                    promised_date,
                    effective_status,
                    rfq_ref,
                    self.mode,
                    cut_until,
                    session_id,
                    category or "",
                    f"Generada en modo {self.mode} desde propuesta #{proposal_id}{sess_suffix}{cat_suffix}",
                    created_by,
                    now_ts,
                ),
            )
            po_id = int(po_cur.lastrowid)
            conn.execute(
                """
                INSERT INTO purchase_order_history (
                    po_id, event_type, old_promised_date, new_promised_date,
                    comment, created_by, created_at
                ) VALUES (?, 'created', NULL, ?, ?, ?, ?)
                """,
                (po_id, promised_date, f"RFQ borrador {rfq_ref} creada en {self.mode}{sess_suffix}{cat_suffix}", created_by, now_ts),
            )
            subtotal_no_iva = 0.0
            po_line_map: Dict[int, int] = {}
            for l in lines:
                pol_cur = conn.execute(
                    """
                    INSERT INTO purchase_order_lines (
                        po_id, product_id, qty_ordered, qty_received, unit_cost,
                        for_exhibition, target_store_id, replaces_exhibition_product_id,
                        is_for_customer_order, line_status
                    ) VALUES (?, ?, ?, 0, ?, ?, ?, ?, 0, 'open')
                    """,
                    (
                        po_id,
                        l["product_id"],
                        float(l["approved_qty"]),
                        float(l["unit_cost"]),
                        1 if l.get("is_exhibition_line") else 0,
                        l.get("target_store_id"),
                        l.get("exit_product_id"),
                    ),
                )
                po_line_id = int(pol_cur.lastrowid)
                subtotal_no_iva += float(l["approved_qty"]) * float(l["unit_cost"] or 0.0)
                if l.get("id"):
                    po_line_map[int(l["id"])] = po_line_id
                    conn.execute(
                        """
                        UPDATE order_proposal_lines
                        SET odoo_rfq_ref = ?, po_id = ?, po_line_id = ?, line_status = 'creada_en_odoo'
                        WHERE id = ?
                        """,
                        (rfq_ref, po_id, po_line_id, l["id"]),
                    )
                if l.get("session_line_id"):
                    conn.execute(
                        """
                        UPDATE purchase_session_lines
                        SET state = 'oc_borrador', po_id = ?, po_line_id = ?, odoo_ref = ?,
                            updated_by = ?, updated_at = ?, version = version + 1
                        WHERE id = ?
                        """,
                        (po_id, po_line_id, rfq_ref, created_by, now_ts, l["session_line_id"]),
                    )
                if l.get("is_exhibition_line") and l.get("target_store_id"):
                    prod_row = conn.execute("SELECT category FROM products WHERE id = ?", (l["product_id"],)).fetchone()
                    conn.execute(
                        """
                        INSERT INTO exhibition_reservations (
                            store_id, category, enter_product_id, exit_product_id,
                            proposal_line_id, status, created_at
                        ) VALUES (?, ?, ?, ?, ?, 'apartado', ?)
                        """,
                        (
                            l["target_store_id"],
                            prod_row["category"] if prod_row else "",
                            l["product_id"],
                            l.get("exit_product_id"),
                            l.get("id"),
                            now_ts,
                        ),
                    )
            conn.execute(
                """
                INSERT INTO purchase_order_sources (
                    po_id, proposal_id, session_id, category, lines_count,
                    subtotal_no_iva, added_by, added_at, approved_by, approved_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    po_id,
                    proposal_id,
                    session_id,
                    category or "",
                    len(lines),
                    round(subtotal_no_iva, 2),
                    created_by,
                    now_ts,
                    created_by,
                    now_ts,
                ),
            )
            self._record_outbox(
                conn,
                idempotency_key=f"panel:prop{proposal_id}:sup{supplier_id}:create",
                operation="rfq_draft_create",
                po_id=po_id,
                proposal_id=proposal_id,
                supplier_id=supplier_id,
                payload={
                    **payload,
                    "po_id": po_id,
                    "odoo_partner_id": sup["odoo_partner_id"] if (sup and "odoo_partner_id" in sup.keys()) else None,
                    "origin": f"panel:prop{proposal_id}:sup{supplier_id}",
                },
                created_by=created_by,
            )
            doc["po_id"] = po_id
            doc["supplier_id"] = supplier_id
            doc["merged"] = False
            doc["po_line_map"] = po_line_map
            created_docs.append(doc)
        return created_docs

    def merge_into_draft_rfq(
        self,
        conn: sqlite3.Connection,
        *,
        target_po_id: int,
        proposal_id: int,
        approved_lines: List[Dict[str, Any]],
        created_by: str,
        on_behalf_of: Optional[str] = None,
        session_id: Optional[int] = None,
        category: str = "",
    ) -> Optional[Dict[str, Any]]:
        """Suma líneas aprobadas de otra categoría a una OC en borrador abierta dentro de su ventana de corte."""
        po = conn.execute(
            "SELECT * FROM purchase_orders WHERE id = ?",
            (int(target_po_id),),
        ).fetchone()
        if not po or po["status"] != "draft" or not approved_lines:
            return None
        if int(po["supplier_id"]) != int(approved_lines[0]["supplier_id"]):
            return None
        today = today_iso()
        if po["cut_window_until"] and today > str(po["cut_window_until"]):
            return None

        supplier_id = int(po["supplier_id"])
        rfq_ref = po["odoo_rfq_ref"] or po["po_number"]
        now_ts = now_iso()
        sup = conn.execute("SELECT name FROM suppliers WHERE id = ?", (supplier_id,)).fetchone()
        sup_name = sup["name"] if sup else f"Proveedor #{supplier_id}"

        subtotal_no_iva = 0.0
        po_line_map: Dict[int, int] = {}
        for l in approved_lines:
            if int(l["supplier_id"]) != supplier_id:
                continue
            pol_cur = conn.execute(
                """
                INSERT INTO purchase_order_lines (
                    po_id, product_id, qty_ordered, qty_received, unit_cost,
                    for_exhibition, target_store_id, replaces_exhibition_product_id,
                    is_for_customer_order, line_status
                ) VALUES (?, ?, ?, 0, ?, ?, ?, ?, 0, 'open')
                """,
                (
                    int(po["id"]),
                    l["product_id"],
                    float(l["approved_qty"]),
                    float(l["unit_cost"]),
                    1 if l.get("is_exhibition_line") else 0,
                    l.get("target_store_id"),
                    l.get("exit_product_id"),
                ),
            )
            po_line_id = int(pol_cur.lastrowid)
            subtotal_no_iva += float(l["approved_qty"]) * float(l["unit_cost"] or 0.0)
            if l.get("id"):
                po_line_map[int(l["id"])] = po_line_id
                conn.execute(
                    """
                    UPDATE order_proposal_lines
                    SET odoo_rfq_ref = ?, po_id = ?, po_line_id = ?, line_status = 'creada_en_odoo'
                    WHERE id = ?
                    """,
                    (rfq_ref, int(po["id"]), po_line_id, l["id"]),
                )
            if l.get("session_line_id"):
                conn.execute(
                    """
                    UPDATE purchase_session_lines
                    SET state = 'oc_borrador', po_id = ?, po_line_id = ?, odoo_ref = ?,
                        updated_by = ?, updated_at = ?, version = version + 1
                    WHERE id = ?
                    """,
                    (int(po["id"]), po_line_id, rfq_ref, created_by, now_ts, l["session_line_id"]),
                )
            if l.get("is_exhibition_line") and l.get("target_store_id"):
                prod_row = conn.execute("SELECT category FROM products WHERE id = ?", (l["product_id"],)).fetchone()
                conn.execute(
                    """
                    INSERT INTO exhibition_reservations (
                        store_id, category, enter_product_id, exit_product_id,
                        proposal_line_id, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, 'apartado', ?)
                    """,
                    (
                        l["target_store_id"],
                        prod_row["category"] if prod_row else "",
                        l["product_id"],
                        l.get("exit_product_id"),
                        l.get("id"),
                        now_ts,
                    ),
                )

        existing_cats = [c.strip() for c in str(po["category"] or "").split(",") if c.strip()]
        if category and category not in existing_cats:
            existing_cats.append(category)
        merged_cat_label = ", ".join(existing_cats)
        note_append = f" | Sumada propuesta #{proposal_id} (Sesión #{session_id or '-'} · {category or 'General'})"
        conn.execute(
            "UPDATE purchase_orders SET category = ?, notes = COALESCE(notes, '') || ? WHERE id = ?",
            (merged_cat_label, note_append, int(po["id"])),
        )
        conn.execute(
            """
            INSERT INTO purchase_order_history (
                po_id, event_type, old_promised_date, new_promised_date,
                comment, created_by, created_at
            ) VALUES (?, 'merged', ?, ?, ?, ?, ?)
            """,
            (
                int(po["id"]),
                po["current_promised_date"],
                po["current_promised_date"],
                f"Sumadas {len(approved_lines)} líneas de {category or 'categoría'} (propuesta #{proposal_id}, sesión #{session_id or '-'}) a OC borrador {rfq_ref}",
                created_by,
                now_ts,
            ),
        )
        conn.execute(
            """
            INSERT INTO purchase_order_sources (
                po_id, proposal_id, session_id, category, lines_count,
                subtotal_no_iva, added_by, added_at, approved_by, approved_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(po["id"]),
                proposal_id,
                session_id,
                category or "",
                len(approved_lines),
                round(subtotal_no_iva, 2),
                created_by,
                now_ts,
                created_by,
                now_ts,
            ),
        )
        doc = self._log_sandbox_doc(
            conn,
            doc_type="rfq_draft_merge",
            prefix="MRG",
            summary=f"Líneas sumadas a OC borrador {rfq_ref} ({sup_name}, +{len(approved_lines)} líneas · {category})",
            payload={
                "target_po_id": int(po["id"]),
                "target_rfq_ref": rfq_ref,
                "proposal_id": proposal_id,
                "session_id": session_id,
                "category": category,
                "supplier_id": supplier_id,
                "lines": [
                    {
                        "product_id": l["product_id"],
                        "sku": l.get("sku"),
                        "qty": float(l["approved_qty"]),
                        "unit_cost": float(l["unit_cost"]),
                    }
                    for l in approved_lines
                ],
            },
            created_by=created_by,
            on_behalf_of=on_behalf_of,
        )
        self._record_outbox(
            conn,
            idempotency_key=f"panel:prop{proposal_id}:sup{supplier_id}:merge:{int(po['id'])}",
            operation="rfq_draft_merge",
            po_id=int(po["id"]),
            proposal_id=proposal_id,
            supplier_id=supplier_id,
            payload={
                "target_po_id": int(po["id"]),
                "target_rfq_ref": rfq_ref,
                "proposal_id": proposal_id,
                "session_id": session_id,
                "category": category,
                "supplier_id": supplier_id,
                "lines": [
                    {
                        "product_id": l["product_id"],
                        "sku": l.get("sku"),
                        "qty": float(l["approved_qty"]),
                        "unit_cost": float(l["unit_cost"]),
                    }
                    for l in approved_lines
                ],
            },
            created_by=created_by,
        )
        doc["po_id"] = int(po["id"])
        doc["external_ref"] = rfq_ref
        doc["supplier_id"] = supplier_id
        doc["merged"] = True
        doc["po_line_map"] = po_line_map
        return doc

    def confirm_draft_rfq(
        self,
        conn: sqlite3.Connection,
        *,
        po_id: int,
        confirmed_by: str,
        reason: str = "",
        on_behalf_of: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Confirma una OC en borrador (pasa de 'draft' a 'open' y actualiza líneas de sesión a 'oc_confirmada')."""
        po = conn.execute("SELECT * FROM purchase_orders WHERE id = ?", (int(po_id),)).fetchone()
        if not po:
            from security import SecurityError
            raise SecurityError(f"Orden de compra #{po_id} no encontrada.", status_code=404, code="not_found")
        if po["status"] != "draft":
            from security import SecurityError
            raise SecurityError(
                f"La OC {po['po_number']} no está en borrador (estado actual: {po['status']}).",
                status_code=409,
                code="invalid_po_status",
            )
        now_ts = now_iso()
        conn.execute(
            "UPDATE purchase_orders SET status = 'open', confirmed_at = ? WHERE id = ?",
            (now_ts, int(po_id)),
        )
        conn.execute(
            """
            INSERT INTO purchase_order_history (
                po_id, event_type, old_promised_date, new_promised_date,
                comment, created_by, created_at
            ) VALUES (?, 'confirmed', ?, ?, ?, ?, ?)
            """,
            (
                int(po_id),
                po["current_promised_date"],
                po["current_promised_date"],
                reason or f"OC {po['po_number']} confirmada",
                confirmed_by,
                now_ts,
            ),
        )
        conn.execute(
            """
            UPDATE purchase_session_lines
            SET state = 'oc_confirmada', updated_by = ?, updated_at = ?, version = version + 1
            WHERE po_id = ? AND state = 'oc_borrador'
            """,
            (confirmed_by, now_ts, int(po_id)),
        )
        doc = self._log_sandbox_doc(
            conn,
            doc_type="rfq_confirm",
            prefix="CNF",
            summary=f"Confirmación de OC {po['po_number']}",
            payload={"po_id": int(po_id), "po_number": po["po_number"], "reason": reason},
            created_by=confirmed_by,
            on_behalf_of=on_behalf_of,
        )
        self._record_outbox(
            conn,
            idempotency_key=f"panel:po{int(po_id)}:confirm",
            operation="rfq_confirm",
            po_id=int(po_id),
            proposal_id=None,
            supplier_id=int(po["supplier_id"]) if po["supplier_id"] is not None else None,
            payload={"po_id": int(po_id), "po_number": po["po_number"], "reason": reason},
            created_by=confirmed_by,
        )
        doc["po_id"] = int(po_id)
        doc["po_number"] = po["po_number"]
        return doc

    # ------------------------------------------------------------------
    # 10.2 Reglas de lista de precios / Descuentos programados y dinámicos
    # ------------------------------------------------------------------

    def schedule_pricelist_batch(
        self,
        conn: sqlite3.Connection,
        *,
        batch_id: int,
        batch_name: str,
        batch_type: str,
        start_date: str,
        end_date: str,
        lines: List[Dict[str, Any]],
        created_by: str,
        on_behalf_of: Optional[str] = None,
        apply_immediately: bool = False,
    ) -> Dict[str, Any]:
        """Simula la programación o aplicación de reglas de lista de precios en Odoo."""
        payload = {
            "batch_id": batch_id,
            "name": batch_name,
            "batch_type": batch_type,
            "start_date": start_date,
            "end_date": end_date,
            "apply_immediately": apply_immediately,
            "lines": lines,
        }
        doc = self._log_sandbox_doc(
            conn,
            doc_type="pricelist_rule",
            prefix="PL",
            summary=f"Lote de descuentos '{batch_name}' ({len(lines)} productos, {start_date} a {end_date})",
            payload=payload,
            created_by=created_by,
            on_behalf_of=on_behalf_of,
            status="sandbox_applied" if apply_immediately else "sandbox_scheduled",
        )
        conn.execute(
            "UPDATE discount_batches SET odoo_pricelist_ref = ?, updated_at = ? WHERE id = ?",
            (doc["external_ref"], now_iso(), batch_id),
        )
        if apply_immediately:
            for l in lines:
                conn.execute(
                    "UPDATE products SET current_discount_pct = ? WHERE id = ?",
                    (float(l["new_discount_pct"]), int(l["product_id"])),
                )
        return doc

    def cancel_pricelist_batch(
        self,
        conn: sqlite3.Connection,
        *,
        batch_id: int,
        batch_name: str,
        created_by: str,
        reason: str,
        on_behalf_of: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self._log_sandbox_doc(
            conn,
            doc_type="pricelist_cancel",
            prefix="PLC",
            summary=f"Cancelación de lote '{batch_name}' (#{batch_id}): {reason}",
            payload={"batch_id": batch_id, "name": batch_name, "reason": reason},
            created_by=created_by,
            on_behalf_of=on_behalf_of,
            status="sandbox_cancelled",
        )

    # ------------------------------------------------------------------
    # 10.3 Traslados internos (intercambios y poner en piso / pasar a bodega)
    # ------------------------------------------------------------------

    def create_internal_transfer(
        self,
        conn: sqlite3.Connection,
        *,
        transfer_kind: str,
        store_id: int,
        lines: List[Dict[str, Any]],
        created_by: str,
        on_behalf_of: Optional[str] = None,
        execute_balance_move: bool = False,
        request_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Crea un traslado interno borrador (o ejecuta movimiento Piso <-> Bodega en sandbox)."""
        if execute_balance_move:
            required_by_prod_loc: Dict[tuple, float] = {}
            for l in lines:
                pid = int(l["product_id"])
                qty = float(l.get("qty", 1))
                src_loc = int(l["from_location_id"])
                dst_loc = int(l["to_location_id"])
                if qty <= 0:
                    raise ValueError(f"La cantidad a trasladar para el producto #{pid} debe ser mayor a cero.")
                if src_loc == dst_loc:
                    raise ValueError(f"La ubicación origen y destino (#{src_loc}) no pueden ser la misma.")
                required_by_prod_loc[(pid, src_loc)] = required_by_prod_loc.get((pid, src_loc), 0.0) + qty

            for (pid, src_loc), req_qty in required_by_prod_loc.items():
                src_row = conn.execute(
                    "SELECT id, qty_physical, qty_reserved FROM inventory_balances WHERE product_id = ? AND location_id = ?",
                    (pid, src_loc),
                ).fetchone()
                avail_qty = (
                    float(src_row["qty_physical"] or 0.0) - float(src_row["qty_reserved"] or 0.0)
                    if src_row
                    else 0.0
                )
                if not src_row or avail_qty + 1e-9 < req_qty:
                    raise ValueError(
                        f"Existencia disponible insuficiente (libre de apartado) en ubicación origen #{src_loc} para el producto #{pid}."
                    )

        payload = {
            "transfer_kind": transfer_kind,
            "store_id": store_id,
            "request_id": request_id,
            "execute_balance_move": execute_balance_move,
            "lines": lines,
        }
        doc = self._log_sandbox_doc(
            conn,
            doc_type="floor_move" if execute_balance_move else "internal_transfer",
            prefix="TRF",
            summary=f"Traslado interno ({transfer_kind}) tienda #{store_id} ({len(lines)} movimientos)",
            payload=payload,
            created_by=created_by,
            on_behalf_of=on_behalf_of,
            status="sandbox_done" if execute_balance_move else "sandbox_draft",
        )
        if request_id is not None:
            conn.execute(
                "UPDATE exchange_requests SET odoo_transfer_ref = ?, updated_at = ? WHERE id = ?",
                (doc["external_ref"], now_iso(), request_id),
            )

        if execute_balance_move:
            now = now_iso()
            today = today_iso()
            for l in lines:
                pid = int(l["product_id"])
                qty = float(l.get("qty", 1))
                src_loc = int(l["from_location_id"])
                dst_loc = int(l["to_location_id"])
                # Descontar origen (validando nuevamente existencia libre de apartado)
                src_row = conn.execute(
                    "SELECT id, qty_physical, qty_reserved FROM inventory_balances WHERE product_id = ? AND location_id = ?",
                    (pid, src_loc),
                ).fetchone()
                avail_qty = (
                    float(src_row["qty_physical"] or 0.0) - float(src_row["qty_reserved"] or 0.0)
                    if src_row
                    else 0.0
                )
                if not src_row or avail_qty + 1e-9 < qty:
                    raise ValueError(
                        f"Existencia disponible insuficiente (libre de apartado) en ubicación origen #{src_loc} para el producto #{pid}."
                    )
                conn.execute(
                    "UPDATE inventory_balances SET qty_physical = qty_physical - ?, updated_at = ? WHERE id = ?",
                    (qty, now, src_row["id"]),
                )
                # Sumar destino
                dst_row = conn.execute(
                    "SELECT id FROM inventory_balances WHERE product_id = ? AND location_id = ?",
                    (pid, dst_loc),
                ).fetchone()
                if dst_row:
                    conn.execute(
                        "UPDATE inventory_balances SET qty_physical = qty_physical + ?, updated_at = ? WHERE id = ?",
                        (qty, now, dst_row["id"]),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO inventory_balances (product_id, location_id, qty_physical, qty_reserved, updated_at)
                        VALUES (?, ?, ?, 0, ?)
                        """,
                        (pid, dst_loc, qty, now),
                    )
                # Si entra a piso y el producto no tenía fecha de primera exhibición, inicializarla
                dst_meta = conn.execute("SELECT location_type FROM locations WHERE id = ?", (dst_loc,)).fetchone()
                if dst_meta and dst_meta["location_type"] == "store_floor":
                    conn.execute(
                        """
                        UPDATE products
                        SET first_exhibition_date = COALESCE(first_exhibition_date, ?)
                        WHERE id = ?
                        """,
                        (today, pid),
                    )
        return doc

    # ------------------------------------------------------------------
    # Seguimiento de órdenes de compra vencidas (D2)
    # ------------------------------------------------------------------

    def cancel_purchase_order(
        self,
        conn: sqlite3.Connection,
        *,
        po_id: int,
        created_by: str,
        reason: str,
        on_behalf_of: Optional[str] = None,
    ) -> Dict[str, Any]:
        po = conn.execute("SELECT * FROM purchase_orders WHERE id = ?", (po_id,)).fetchone()
        if not po:
            raise ValueError(f"Orden de compra #{po_id} no encontrada.")
        po_status = str(po["status"] or "").strip().lower()
        if po_status == "received":
            raise ValueError(f"No se puede cancelar la OC {po['po_number']} porque ya fue recibida.")
        if po_status == "cancelled":
            raise ValueError(f"La OC {po['po_number']} ya se encuentra cancelada.")

        conn.execute("UPDATE purchase_orders SET status = 'cancelled' WHERE id = ?", (po_id,))
        conn.execute("UPDATE purchase_order_lines SET line_status = 'cancelled' WHERE po_id = ?", (po_id,))
        # Liberar bloqueo anti-duplicidad de líneas de sesión ligadas a esta OC (Claude C6)
        conn.execute(
            """
            UPDATE purchase_session_lines
            SET state = 'descartado', reason_code = 'oc_cancelada',
                reason_text = ?, updated_by = ?, updated_at = ?, version = version + 1
            WHERE po_id = ? AND state IN ('oc_borrador', 'oc_confirmada')
            """,
            (f"OC {po['po_number']} cancelada: {reason}", created_by, now_iso(), po_id),
        )
        conn.execute(
            """
            INSERT INTO purchase_order_history (
                po_id, event_type, old_promised_date, new_promised_date,
                comment, created_by, created_at
            ) VALUES (?, 'cancel', ?, NULL, ?, ?, ?)
            """,
            (po_id, po["current_promised_date"], reason, created_by, now_iso()),
        )
        return self._log_sandbox_doc(
            conn,
            doc_type="po_cancel",
            prefix="POC",
            summary=f"Cancelación de OC {po['po_number']}: {reason}",
            payload={"po_id": po_id, "po_number": po["po_number"], "reason": reason},
            created_by=created_by,
            on_behalf_of=on_behalf_of,
            status="sandbox_cancelled",
        )

    def reschedule_purchase_order(
        self,
        conn: sqlite3.Connection,
        *,
        po_id: int,
        new_promised_date: str,
        created_by: str,
        comment: str,
        on_behalf_of: Optional[str] = None,
    ) -> Dict[str, Any]:
        po = conn.execute("SELECT * FROM purchase_orders WHERE id = ?", (po_id,)).fetchone()
        if not po:
            raise ValueError(f"Orden de compra #{po_id} no encontrada.")
        po_status = str(po["status"] or "").strip().lower()
        if po_status in ("received", "cancelled"):
            raise ValueError(
                f"No se puede reprogramar la OC {po['po_number']} en estatus '{po['status']}'."
            )

        clean_date = str(new_promised_date or "").strip()[:10]
        if len(clean_date) != 10:
            raise ValueError("La nueva fecha compromiso debe tener formato válido YYYY-MM-DD.")
        try:
            parsed_new_dt = date.fromisoformat(clean_date)
        except ValueError:
            raise ValueError("La nueva fecha compromiso debe tener formato válido YYYY-MM-DD.")

        raw_order_dt = str(po["order_date"] or "").strip()[:10]
        if len(raw_order_dt) == 10:
            try:
                order_dt = date.fromisoformat(raw_order_dt)
                if parsed_new_dt < order_dt:
                    raise ValueError(
                        f"La nueva fecha compromiso ({clean_date}) no puede ser anterior a la fecha de la orden ({raw_order_dt})."
                    )
            except ValueError as exc:
                if "no puede ser anterior" in str(exc):
                    raise

        old_date = po["current_promised_date"]
        conn.execute(
            "UPDATE purchase_orders SET current_promised_date = ? WHERE id = ?",
            (clean_date, po_id),
        )
        conn.execute(
            """
            INSERT INTO purchase_order_history (
                po_id, event_type, old_promised_date, new_promised_date,
                comment, created_by, created_at
            ) VALUES (?, 'request_date', ?, ?, ?, ?, ?)
            """,
            (po_id, old_date, clean_date, comment, created_by, now_iso()),
        )
        return self._log_sandbox_doc(
            conn,
            doc_type="po_reschedule",
            prefix="POR",
            summary=f"Nueva fecha compromiso OC {po['po_number']}: {old_date} → {clean_date}",
            payload={
                "po_id": po_id,
                "po_number": po["po_number"],
                "old_promised_date": old_date,
                "new_promised_date": clean_date,
                "comment": comment,
            },
            created_by=created_by,
            on_behalf_of=on_behalf_of,
            status="sandbox_updated",
        )

    # ------------------------------------------------------------------
    # Sincronización de alta de producto
    # ------------------------------------------------------------------

    def register_product_sync(
        self,
        conn: sqlite3.Connection,
        *,
        product_id: int,
        sku: str,
        name: str,
        created_by: str,
    ) -> Dict[str, Any]:
        now = now_iso()
        conn.execute("UPDATE products SET odoo_synced_at = ? WHERE id = ?", (now, product_id))
        return self._log_sandbox_doc(
            conn,
            doc_type="product_sync",
            prefix="PRD",
            summary=f"Alta de producto sincronizada en sandbox: {sku} — {name}",
            payload={"product_id": product_id, "sku": sku, "name": name},
            created_by=created_by,
            status="sandbox_synced",
        )


_DEFAULT_ADAPTER = OdooAdapter(mode="sandbox")


def get_odoo_adapter() -> OdooAdapter:
    return _DEFAULT_ADAPTER
