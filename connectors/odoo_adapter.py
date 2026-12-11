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
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from db import now_iso, today_iso


class OdooAdapter:
    """Interfaz limpia para operaciones hacia Odoo 19 (por defecto en modo sandbox local)."""

    def __init__(self, mode: str = "sandbox"):
        self.mode = mode  # "sandbox" | "odoo19" (futuro)

    def get_status(self, conn: Optional[sqlite3.Connection] = None) -> Dict[str, Any]:
        doc_count = 0
        last_doc_at = None
        if conn is not None:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt, MAX(created_at) AS last_at FROM sandbox_odoo_documents"
            ).fetchone()
            if row:
                doc_count = int(row["cnt"] or 0)
                last_doc_at = row["last_at"]
        return {
            "mode": self.mode,
            "is_sandbox": self.mode == "sandbox",
            "target_version": "Odoo 19",
            "connected_to_live_odoo": False,
            "sandbox_documents_count": doc_count,
            "last_sandbox_write_at": last_doc_at,
            "label": "Modo sandbox local (sin conexión activa a Odoo 19)",
        }

    def _next_ref(self, conn: sqlite3.Connection, prefix: str) -> str:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM sandbox_odoo_documents WHERE external_ref LIKE ?",
            (f"SANDBOX-{prefix}-%",),
        ).fetchone()
        seq = int(row["cnt"] or 0) + 1
        return f"SANDBOX-{prefix}-{seq:04d}"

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
    ) -> List[Dict[str, Any]]:
        """Crea 1 RFQ borrador por proveedor en modo sandbox y refleja la OC como 'open'."""
        by_supplier: Dict[int, List[Dict[str, Any]]] = {}
        for line in approved_lines:
            qty = float(line.get("approved_qty") or 0)
            if qty <= 0:
                continue
            by_supplier.setdefault(int(line["supplier_id"]), []).append(line)

        created_docs: List[Dict[str, Any]] = []
        today = today_iso()
        base_dt = datetime.strptime(today, "%Y-%m-%d")

        for supplier_id, lines in by_supplier.items():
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
            payload = {
                "proposal_id": proposal_id,
                "supplier_id": supplier_id,
                "supplier_name": sup_name,
                "order_date": today,
                "promised_date": promised_date,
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
            doc = self._log_sandbox_doc(
                conn,
                doc_type="rfq_draft",
                prefix="RFQ",
                summary=f"Solicitud de cotización borrador para {sup_name} ({len(lines)} líneas, llegada est. {promised_date})",
                payload=payload,
                created_by=created_by,
                on_behalf_of=on_behalf_of,
            )
            rfq_ref = doc["external_ref"]

            # Crear OC en tabla local `purchase_orders` para que se refleje como "por llegar"
            po_cur = conn.execute(
                """
                INSERT INTO purchase_orders (
                    po_number, supplier_id, order_date, original_promised_date,
                    current_promised_date, status, is_for_customer_order,
                    odoo_rfq_ref, notes, created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, 'open', 0, ?, ?, ?, ?)
                """,
                (
                    rfq_ref,
                    supplier_id,
                    today,
                    promised_date,
                    promised_date,
                    rfq_ref,
                    f"Generada en modo sandbox desde propuesta #{proposal_id}",
                    created_by,
                    now_iso(),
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
                (po_id, promised_date, f"RFQ borrador {rfq_ref} creada en sandbox", created_by, now_iso()),
            )
            for l in lines:
                conn.execute(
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
                if l.get("id"):
                    conn.execute(
                        "UPDATE order_proposal_lines SET odoo_rfq_ref = ?, line_status = 'creada_en_odoo' WHERE id = ?",
                        (rfq_ref, l["id"]),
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
                            now_iso(),
                        ),
                    )
            doc["po_id"] = po_id
            created_docs.append(doc)
        return created_docs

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
                # Descontar origen
                src_row = conn.execute(
                    "SELECT id, qty_physical FROM inventory_balances WHERE product_id = ? AND location_id = ?",
                    (pid, src_loc),
                ).fetchone()
                if not src_row or float(src_row["qty_physical"]) < qty:
                    raise ValueError(
                        f"Existencia insuficiente en ubicación origen #{src_loc} para el producto #{pid}."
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
        conn.execute("UPDATE purchase_orders SET status = 'cancelled' WHERE id = ?", (po_id,))
        conn.execute("UPDATE purchase_order_lines SET line_status = 'cancelled' WHERE po_id = ?", (po_id,))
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
        old_date = po["current_promised_date"]
        conn.execute(
            "UPDATE purchase_orders SET current_promised_date = ? WHERE id = ?",
            (new_promised_date, po_id),
        )
        conn.execute(
            """
            INSERT INTO purchase_order_history (
                po_id, event_type, old_promised_date, new_promised_date,
                comment, created_by, created_at
            ) VALUES (?, 'request_date', ?, ?, ?, ?, ?)
            """,
            (po_id, old_date, new_promised_date, comment, created_by, now_iso()),
        )
        return self._log_sandbox_doc(
            conn,
            doc_type="po_reschedule",
            prefix="POR",
            summary=f"Nueva fecha compromiso OC {po['po_number']}: {old_date} → {new_promised_date}",
            payload={
                "po_id": po_id,
                "po_number": po["po_number"],
                "old_promised_date": old_date,
                "new_promised_date": new_promised_date,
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
