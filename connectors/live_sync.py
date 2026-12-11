"""Orquestador de extracción 100% SOLO LECTURA hacia `panel_maestro/data/panel_maestro.db`.

Conecta y extrae datos reales sin modificar absolutamente nada en los sistemas externos:
1. SMueblería ERP (SOAP `ObtenerProductosInventariosSucursalesTodos` — solo lectura).
2. LPPT PROVEDORES (Google Sheets scope `spreadsheets.readonly`: `Principal` + `Lista de precio`)
   y `G:\\Mi unidad\\PROYECTOS FINALES\\LPPT\\sheet_data.csv` (solo lectura).
3. GitHub `ikerreyna3942-debug/MCP-REPOCITORIO` (Prioridad 1) + carpeta local
   `Cotizacipón` indexada en RAM (Prioridad 2, cero copias/creación/borrado).
4. Odoo 19 JSON-RPC (`search_read` / `fields_get` únicamente; reporta `sin_credenciales` si no aplica).

Conserva siempre `users`, `approval_delegates`, `parameters`, `store_capacities`,
`saved_views` y la tabla inalterable `audit_log`.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from connectors.lppt_readonly import get_lppt_client
from connectors.odoo_adapter import get_odoo_adapter
from connectors.odoo_readonly import get_odoo_readonly_client
from connectors.smuebleria_readonly import canonicalize_category, get_smuebleria_client
from db import get_connection, init_db, now_iso, today_iso
from security import record_audit
from services.github_photos import get_photo_index

KNOWN_IMPORTED_SUPPLIERS = {
    "HANGKAI",
    "SKANOR",
    "SKANOR INDUSTRIAS",
    "KUDU",
    "KUDU DECORACION",
    "FUSION",
    "ARTEX",
    "YOYO",
}


def _clean_supplier_name(raw: str) -> str:
    name = " ".join((raw or "").strip().split())
    if not name:
        return "Sin proveedor"
    # Unificar variantes conocidas (PM Sec. 18: "Skanor" y "Skanor Industrias")
    up = unicodedata.normalize("NFD", name)
    up = "".join(c for c in up if unicodedata.category(c) != "Mn").upper()
    if up in ("SKANOR", "SKANOR INDUSTRIAS"):
        return "Skanor Industrias"
    if up in ("CASA AURA", "CASAAURA"):
        return "Casa Aura"
    if up in ("MILLET", "MILLET MUEBLES"):
        return "Millet Muebles"
    if up in ("BLOQUEART", "BLOQUE ART"):
        return "Bloqueart"
    if up in ("HANGKAI", "HANGKAI FURNITURE"):
        return "Hangkai Furniture"
    if up.startswith("ZZ(DESCONTINUADO)"):
        cleaned = name[len("zz(DESCONTINUADO)"):].strip(" -")
        return cleaned if cleaned else "Descontinuado"
    return name


def _slug_code(name: str) -> str:
    up = unicodedata.normalize("NFD", name or "SIN_PROV")
    up = "".join(c for c in up if unicodedata.category(c) != "Mn").upper()
    code = re.sub(r"[^A-Z0-9]+", "_", up).strip("_")
    return (code or "SIN_PROV")[:32]


def _infer_top_subcategory(category: str, catalog_subcat: str) -> str:
    """Agrupa subcategorías finas del catálogo en subcategorías de Top comparables (PM Sec. 18)."""
    cat = category or "Sin categoría"
    sub = unicodedata.normalize("NFD", (catalog_subcat or "").strip())
    sub = "".join(c for c in sub if unicodedata.category(c) != "Mn").upper()

    if cat == "Salas":
        if any(w in sub for w in ("MODULAR", "EN L", "ESQUINERO", "CHAISE")):
            return "Salas modulares"
        if any(w in sub for w in ("SILLON", "POLTRONA", "RECLINABLE", "TABURETE", "PUFF")):
            return "Sillones"
        return "Sofás"
    if cat == "Comedores":
        if any(w in sub for w in ("SILLA", "BANCO", "BANC")):
            return "Sillas de comedor"
        return "Mesas de comedor"
    if cat == "Recámaras":
        if "BURO" in sub:
            return "Burós"
        return "Camas y cabeceras"
    if cat == "Auxiliares":
        return "Buffets y credenzas"
    if cat == "Mesas de sala":
        return "Mesas de sala"
    if cat == "Exterior":
        return "Muebles de exterior"
    return cat


def _ensure_extra_locations(conn: sqlite3.Connection) -> Dict[str, int]:
    """Garantiza que existan todas las ubicaciones (incluyendo MERMAS y CONSIGNAS)."""
    extras = [
        ("MERMAS", "Mermas", "mermas", None, 0),
        ("CONSIGNAS", "Consignas y Préstamos", "consignas", None, 0),
    ]
    for code, name, ltype, sid, sellable in extras:
        conn.execute(
            """
            INSERT OR IGNORE INTO locations (code, name, location_type, store_id, is_sellable, active)
            VALUES (?, ?, ?, ?, ?, 1)
            """,
            (code, name, ltype, sid, sellable),
        )
    rows = conn.execute("SELECT id, code FROM locations").fetchall()
    return {r["code"]: int(r["id"]) for r in rows}


def _ensure_supplier(conn: sqlite3.Connection, raw_name: str, now: str, cache: Dict[str, int]) -> int:
    clean_name = _clean_supplier_name(raw_name)
    key = clean_name.lower()
    if key in cache:
        return cache[key]

    existing = conn.execute(
        "SELECT id FROM suppliers WHERE LOWER(name) = LOWER(?)",
        (clean_name,),
    ).fetchone()
    if existing:
        cache[key] = int(existing["id"])
        return cache[key]

    base_code = _slug_code(clean_name)
    code = base_code
    suffix = 1
    while conn.execute("SELECT 1 FROM suppliers WHERE code = ?", (code,)).fetchone():
        suffix += 1
        code = f"{base_code[:27]}_{suffix}"

    up = unicodedata.normalize("NFD", clean_name)
    up = "".join(c for c in up if unicodedata.category(c) != "Mn").upper()
    is_imp = any(tok in up for tok in KNOWN_IMPORTED_SUPPLIERS)
    origin = "importado" if is_imp else "nacional"
    currency = "USD" if is_imp else "MXN"

    cur = conn.execute(
        """
        INSERT INTO suppliers (
            code, name, origin, currency, freight_days, freight_pct,
            payment_advance_pct, payment_delivery_pct, payment_credit_pct,
            credit_days, payment_trigger_event, measured_lead_time_days,
            container_cbm_capacity, certified_fields_json, active, created_at
        ) VALUES (?, ?, ?, ?, NULL, NULL, 50.0, 50.0, 0.0, 0, 'recepcion', NULL, 68.0, ?, 1, ?)
        """,
        (
            code,
            clean_name,
            origin,
            currency,
            json.dumps({"freight_pct": False, "freight_days": False, "payment_terms": False}),
            now,
        ),
    )
    sid = int(cur.lastrowid)
    cache[key] = sid
    return sid


def _ensure_top_subcategory(
    conn: sqlite3.Connection,
    name: str,
    category: str,
    now: str,
    cache: Dict[str, int],
) -> int:
    key = name.lower()
    if key in cache:
        return cache[key]
    existing = conn.execute("SELECT id FROM top_subcategories WHERE LOWER(name) = LOWER(?)", (name,)).fetchone()
    if existing:
        cache[key] = int(existing["id"])
        return cache[key]
    cur = conn.execute(
        """
        INSERT INTO top_subcategories (name, category, top_size, auto_proposed_size, updated_at)
        VALUES (?, ?, 4, 4, ?)
        """,
        (name, category, now),
    )
    tid = int(cur.lastrowid)
    cache[key] = tid
    return tid


def sync_all_sources(
    db_path: Optional[str | Path] = None,
    *,
    triggered_by: str = "sistema",
    include_local_photos: bool = True,
    include_github_photos: bool = True,
) -> Dict[str, Any]:
    """Ejecuta extracción real 100% SOLO LECTURA de SMueblería, LPPT, Fotos y Odoo hacia SQLite.

    Conserva `users`, `approval_delegates`, `parameters`, `store_capacities`, `saved_views`
    y la tabla inalterable `audit_log`.
    """
    t0 = time.monotonic()
    started_at = now_iso()
    today = today_iso()
    today_dt = datetime.strptime(today, "%Y-%m-%d").date()

    # Garantizar esquema y datos estructurales mínimos si la BD estaba vacía
    path = init_db(db_path)
    conn = get_connection(path)
    try:
        if conn.execute("SELECT COUNT(*) FROM stores").fetchone()[0] == 0:
            from seed_data import seed_all
            conn.close()
            seed_all(path)
            conn = get_connection(path)

        loc_ids = _ensure_extra_locations(conn)
        errors: List[Dict[str, str]] = []

        # ------------------------------------------------------------------
        # 1. SMueblería (SOAP solo lectura)
        # ------------------------------------------------------------------
        sm_data: Optional[Dict[str, Any]] = None
        try:
            sm_client = get_smuebleria_client()
            sm_data = sm_client.fetch_catalog_and_inventory()
        except Exception as exc:
            errors.append({"source": "smuebleria", "error": f"{type(exc).__name__}: {str(exc)[:180]}"})

        # ------------------------------------------------------------------
        # 2. LPPT PROVEDORES (Google Sheets readonly + sheet_data.csv readonly)
        # ------------------------------------------------------------------
        lppt_data: Optional[Dict[str, Any]] = None
        try:
            lppt_client = get_lppt_client()
            lppt_data = lppt_client.fetch_all()
        except Exception as exc:
            errors.append({"source": "lppt", "error": f"{type(exc).__name__}: {str(exc)[:180]}"})

        # ------------------------------------------------------------------
        # 3. Fotos (1: GitHub MCP-REPOCITORIO, 2: Cotizacipón local RAM, 3: Google Drive RAM)
        # ------------------------------------------------------------------
        photo_idx = get_photo_index()
        photo_status: Dict[str, Any] = photo_idx.get_status()
        try:
            if include_github_photos:
                photo_status = photo_idx.sync_now(include_local=include_local_photos)
            elif include_local_photos:
                if photo_status.get("local_fallback_available"):
                    photo_status = photo_idx.sync_local_index()
                elif photo_idx.is_drive_configured():
                    photo_status = photo_idx.sync_drive_index()
        except Exception as exc:
            errors.append({"source": "photos", "error": f"{type(exc).__name__}: {str(exc)[:180]}"})

        # ------------------------------------------------------------------
        # 4. Odoo 19 (solo lectura, opcional según env vars)
        # ------------------------------------------------------------------
        odoo_client = get_odoo_readonly_client()
        odoo_snapshot = odoo_client.fetch_readonly_snapshot()

        if sm_data is None and lppt_data is None:
            finished_at = now_iso()
            summary = {
                "status": "error",
                "started_at": started_at,
                "finished_at": finished_at,
                "elapsed_sec": round(time.monotonic() - t0, 2),
                "errors": errors,
            }
            conn.execute(
                "INSERT INTO sync_runs (started_at, finished_at, status, triggered_by, summary_json) VALUES (?, ?, 'error', ?, ?)",
                (started_at, finished_at, triggered_by, json.dumps(summary, ensure_ascii=False)),
            )
            conn.commit()
            return summary

        sm_products: Dict[str, Dict[str, Any]] = (sm_data or {}).get("products", {})
        lppt_orders_list: List[Dict[str, Any]] = ((lppt_data or {}).get("purchase_orders") or {}).get("orders", [])
        lppt_pricelist: Dict[str, Dict[str, Any]] = (lppt_data or {}).get("price_list", {})
        lppt_csv: Dict[str, Dict[str, Any]] = (lppt_data or {}).get("csv_metadata", {})

        # Construir universo real de SKUs activos = SMueblería (ubicaciones válidas) ∪ OC abiertas en LPPT
        lppt_po_by_sku: Dict[str, Dict[str, Any]] = {}
        for o in lppt_orders_list:
            s = o["sku"]
            if s not in lppt_po_by_sku:
                lppt_po_by_sku[s] = o

        active_skus = sorted(set(sm_products.keys()) | set(lppt_po_by_sku.keys()))

        # Archivar productos sintéticos previos sin eliminarlos (preserva FK de `audit_log` inalterable)
        conn.execute("UPDATE products SET archived = 1")

        # Limpiar snapshots operativos reemplazables (NUNCA tocar `audit_log`, `users`, `parameters`, `saved_views`)
        conn.execute("DELETE FROM inventory_balances")
        conn.execute("DELETE FROM purchase_order_history")
        conn.execute("DELETE FROM purchase_order_lines")
        conn.execute("DELETE FROM purchase_orders")
        conn.execute("DELETE FROM panel_cache")
        conn.execute("DELETE FROM budget_cache")

        sup_cache: Dict[str, int] = {
            r["name"].lower(): int(r["id"])
            for r in conn.execute("SELECT id, name FROM suppliers").fetchall()
        }
        subcat_cache: Dict[str, int] = {
            r["name"].lower(): int(r["id"])
            for r in conn.execute("SELECT id, name FROM top_subcategories").fetchall()
        }

        now = now_iso()
        sku_to_pid: Dict[str, int] = {}
        stats = {
            "products_synced": 0,
            "products_from_smuebleria": len(sm_products),
            "products_only_in_lppt_po": 0,
            "products_with_cost": 0,
            "products_with_list_price": 0,
            "products_with_cbm": 0,
            "products_with_production_days": 0,
            "products_sin_definir_status": 0,
            "products_incomplete_onboarding": 0,
            "inventory_balance_rows": 0,
            "total_units_cedis": 0.0,
            "total_units_floor": 0.0,
            "total_units_store_warehouse": 0.0,
            "total_units_reserved": 0.0,
            "lppt_po_headers": 0,
            "lppt_po_lines": 0,
            "lppt_po_inventory_lines": 0,
            "lppt_po_customer_lines": 0,
            "lppt_po_overdue_lines": 0,
            "lppt_po_overdue_90d_lines": 0,
            "photos_matched_github": 0,
            "photos_matched_github_with_finish": 0,
            "photos_matched_local_cotizacion": 0,
            "photos_matched_drive": 0,
            "photos_without_match": 0,
        }

        # Pre-cargar filas existentes de productos para preservar overrides manuales si los hubiera
        existing_prods = {
            r["sku"]: int(r["id"])
            for r in conn.execute("SELECT id, sku FROM products").fetchall()
        }

        balance_batch: List[Tuple[int, int, float, float, str]] = []

        for sku in active_skus:
            sm = sm_products.get(sku)
            pl = lppt_pricelist.get(sku)
            cm = lppt_csv.get(sku)
            po_sample = lppt_po_by_sku.get(sku)

            if sm is None:
                stats["products_only_in_lppt_po"] += 1

            # Nombre (sin inventar)
            name = (
                (sm["name"] if sm and sm.get("name") else "")
                or (pl["name"] if pl and pl.get("name") else "")
                or (cm["name"] if cm and cm.get("name") else "")
                or (po_sample["product_name"] if po_sample and po_sample.get("product_name") else "")
                or sku
            )

            # Categoría y subcategoría canónicas
            raw_rama = (sm["raw_rama"] if sm else "") or (cm["raw_rama"] if cm else "")
            catalog_subcat = (
                (sm["catalog_subcategory"] if sm and sm.get("catalog_subcategory") else "")
                or (pl["catalog_subcategory"] if pl and pl.get("catalog_subcategory") else "")
                or (cm["catalog_subcategory"] if cm and cm.get("catalog_subcategory") else "")
            )
            category = sm["category"] if sm else canonicalize_category(raw_rama, catalog_subcat)
            top_subcat_name = _infer_top_subcategory(category, catalog_subcat)
            top_subcat_id = _ensure_top_subcategory(conn, top_subcat_name, category, now, subcat_cache)

            # Modelo, estatus y formatos (solo desde siglas reales SMueblería; si no hay -> Sin definir)
            if sm:
                model_name = sm["model_name"]
                status = sm["parsed_status"]
                formats = sm["parsed_formats"]
                is_top_manual = sm["parsed_is_top_manual"]
            else:
                model_name = (
                    (pl["model_name"] if pl and pl.get("model_name") else "")
                    or (cm["model_name"] if cm and cm.get("model_name") else "")
                    or (name.split()[0] if name else sku)
                )
                status = "Sin definir"
                formats = ["Creata"]
                is_top_manual = None

            # Proveedor
            sup_raw = (
                (sm["supplier_name"] if sm and sm.get("supplier_name") else "")
                or (po_sample["supplier_name"] if po_sample and po_sample.get("supplier_name") else "")
                or (pl["supplier_name"] if pl and pl.get("supplier_name") else "")
                or (cm["supplier_name"] if cm and cm.get("supplier_name") else "")
                or "Sin proveedor"
            )
            supplier_id = _ensure_supplier(conn, sup_raw, now, sup_cache)

            # Costo sin inventar (SMueblería > Lista de precio > CSV)
            cost_val = 0.0
            if sm and sm.get("cost") and sm["cost"] > 0:
                cost_val = round(float(sm["cost"]), 2)
            elif pl and pl.get("cost") and pl["cost"] > 0:
                cost_val = round(float(pl["cost"]), 2)
            elif cm and cm.get("cost") and cm["cost"] > 0:
                cost_val = round(float(cm["cost"]), 2)

            # Precio de lista sin inventar (Lista de precio > CSV)
            list_price = 0.0
            if pl and pl.get("list_price") and pl["list_price"] > 0:
                list_price = round(float(pl["list_price"]), 2)
            elif cm and cm.get("list_price") and cm["list_price"] > 0:
                list_price = round(float(cm["list_price"]), 2)

            # CBM y días de producción reales (solo si existen en sheet_data.csv o LPPT; si faltan -> None)
            cbm_val = cm.get("cbm") if cm else None
            if cbm_val is None and po_sample and po_sample.get("cbm_total") and po_sample.get("qty_ordered"):
                unit_cbm = po_sample["cbm_total"] / po_sample["qty_ordered"]
                if 0.001 <= unit_cbm <= 30.0:
                    cbm_val = round(unit_cbm, 4)

            prod_days = cm.get("production_days") if cm else None
            dimensions = (sm["dimensions"] if sm and sm.get("dimensions") else "") or (cm["dimensions"] if cm and cm.get("dimensions") else "")

            certified = {
                "cost": cost_val > 0,
                "list_price": list_price > 0,
                "cbm": cbm_val is not None,
                "production_days": prod_days is not None,
                "status": status != "Sin definir",
            }
            onboarding_ok = 1 if (cost_val > 0 and list_price > 0 and status != "Sin definir") else 0

            # Resolver fotos (1: GitHub -> 2: Cotizacipón RAM -> 3: Google Drive RAM; cero copias)
            ph = photo_idx.get_photos_for_product(sku, product_name=name, auto_sync=False)
            if ph["source"] == "github":
                stats["photos_matched_github"] += 1
                if ph["has_finish_photo"]:
                    stats["photos_matched_github_with_finish"] += 1
            elif ph["source"] == "local_cotizacion":
                stats["photos_matched_local_cotizacion"] += 1
            elif ph["source"] == "google_drive":
                stats["photos_matched_drive"] += 1
            else:
                stats["photos_without_match"] += 1

            if cost_val > 0:
                stats["products_with_cost"] += 1
            if list_price > 0:
                stats["products_with_list_price"] += 1
            if cbm_val is not None:
                stats["products_with_cbm"] += 1
            if prod_days is not None:
                stats["products_with_production_days"] += 1
            if status == "Sin definir":
                stats["products_sin_definir_status"] += 1
            if onboarding_ok == 0:
                stats["products_incomplete_onboarding"] += 1

            if sku in existing_prods:
                pid = existing_prods[sku]
                conn.execute(
                    """
                    UPDATE products SET
                        name = ?, dimensions = ?, category = ?, catalog_subcategory = ?,
                        top_subcategory_id = ?, model_name = ?, supplier_id = ?,
                        cost = ?, list_price = ?, cbm = ?, production_days = ?,
                        status = ?, allowed_formats_json = ?, is_top_manual = ?,
                        onboarding_approved = ?, certified_fields_json = ?,
                        odoo_synced_at = ?, archived = 0
                    WHERE id = ?
                    """,
                    (
                        name, dimensions, category, catalog_subcat,
                        top_subcat_id, model_name, supplier_id,
                        cost_val, list_price, cbm_val, prod_days,
                        status, json.dumps(formats, ensure_ascii=False), is_top_manual,
                        onboarding_ok, json.dumps(certified, ensure_ascii=False),
                        now, pid,
                    ),
                )
            else:
                cur = conn.execute(
                    """
                    INSERT INTO products (
                        sku, name, dimensions, category, catalog_subcategory,
                        top_subcategory_id, model_name, supplier_id,
                        cost, list_price, cbm, production_days,
                        min_order_qty, order_multiple, status,
                        allowed_formats_json, allowed_cities_json, is_top_manual,
                        characteristics_json, created_at, current_discount_pct,
                        onboarding_approved, certified_fields_json, odoo_synced_at, archived
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1, ?, ?, '["Todas"]', ?, '[]', ?, 20.0, ?, ?, ?, 0)
                    """,
                    (
                        sku, name, dimensions, category, catalog_subcat,
                        top_subcat_id, model_name, supplier_id,
                        cost_val, list_price, cbm_val, prod_days,
                        status, json.dumps(formats, ensure_ascii=False), is_top_manual,
                        now, onboarding_ok, json.dumps(certified, ensure_ascii=False), now,
                    ),
                )
                pid = int(cur.lastrowid)
                existing_prods[sku] = pid

            sku_to_pid[sku] = pid
            stats["products_synced"] += 1

            # Saldos reales de SMueblería por ubicación
            if sm:
                for loc_code, (phys, resv) in sm["balances"].items():
                    loc_id = loc_ids.get(loc_code)
                    if not loc_id:
                        continue
                    balance_batch.append((pid, loc_id, round(phys, 2), round(resv, 2), now))
                    stats["total_units_reserved"] += resv
                    if loc_code == "CEDIS":
                        stats["total_units_cedis"] += max(0.0, phys - resv)
                    elif loc_code.endswith("_PISO"):
                        stats["total_units_floor"] += phys
                    elif loc_code.endswith("_BOD"):
                        stats["total_units_store_warehouse"] += max(0.0, phys - resv)

        conn.executemany(
            """
            INSERT INTO inventory_balances (product_id, location_id, qty_physical, qty_reserved, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            balance_batch,
        )
        stats["inventory_balance_rows"] = len(balance_batch)

        # ------------------------------------------------------------------
        # 5. Cargar órdenes de compra abiertas reales desde LPPT `Principal`
        # ------------------------------------------------------------------
        po_groups: Dict[str, List[Dict[str, Any]]] = {}
        for o in lppt_orders_list:
            po_groups.setdefault(o["po_number"], []).append(o)

        for po_num, lines in po_groups.items():
            first = lines[0]
            sup_id = _ensure_supplier(conn, first["supplier_name"], now, sup_cache)
            order_date = first.get("order_date") or today
            # Si no hay fecha compromiso en LPPT, usar fecha compra + 45d (sin inventar fecha futura falsa)
            promised = first.get("promised_date")
            if not promised:
                try:
                    od = datetime.strptime(order_date, "%Y-%m-%d").date()
                    promised = (od + timedelta(days=45)).strftime("%Y-%m-%d")
                except ValueError:
                    promised = today
            all_cust = 1 if all(l["is_for_customer_order"] for l in lines) else 0
            notes_parts = [p for p in (first.get("purchasing_comment"), first.get("supplier_comment")) if p]
            notes = " | ".join(notes_parts)[:300]

            po_cur = conn.execute(
                """
                INSERT INTO purchase_orders (
                    po_number, supplier_id, order_date, original_promised_date,
                    current_promised_date, status, is_for_customer_order,
                    notes, created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, 'open', ?, ?, 'lppt_readonly', ?)
                """,
                (po_num, sup_id, order_date, promised, promised, all_cust, notes, now),
            )
            po_id = int(po_cur.lastrowid)
            stats["lppt_po_headers"] += 1

            conn.execute(
                """
                INSERT INTO purchase_order_history (
                    po_id, event_type, old_promised_date, new_promised_date,
                    comment, created_by, created_at
                ) VALUES (?, 'created', NULL, ?, ?, 'lppt_readonly', ?)
                """,
                (po_id, promised, f"Extraída en solo lectura de LPPT PROVEDORES ({first['status']})", now),
            )

            try:
                prom_dt = datetime.strptime(promised, "%Y-%m-%d").date()
                days_overdue = (today_dt - prom_dt).days
            except ValueError:
                days_overdue = 0

            for l in lines:
                pid = sku_to_pid.get(l["sku"])
                if not pid:
                    continue
                qty_ord = float(l["qty_ordered"])
                qty_rec = min(qty_ord, float(l["qty_shipped"]))
                unit_cost = 0.0
                if l.get("amount") and qty_ord > 0:
                    unit_cost = round(float(l["amount"]) / qty_ord, 2)
                else:
                    p_row = conn.execute("SELECT cost FROM products WHERE id = ?", (pid,)).fetchone()
                    unit_cost = float(p_row["cost"]) if p_row else 0.0

                conn.execute(
                    """
                    INSERT INTO purchase_order_lines (
                        po_id, product_id, qty_ordered, qty_received, unit_cost,
                        is_for_customer_order, line_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        po_id,
                        pid,
                        qty_ord,
                        qty_rec,
                        unit_cost,
                        1 if l["is_for_customer_order"] else 0,
                        "partial" if qty_rec > 0 else "open",
                    ),
                )
                stats["lppt_po_lines"] += 1
                if l["is_for_customer_order"]:
                    stats["lppt_po_customer_lines"] += 1
                else:
                    stats["lppt_po_inventory_lines"] += 1
                if days_overdue > 0:
                    stats["lppt_po_overdue_lines"] += 1
                if days_overdue > 90:
                    stats["lppt_po_overdue_90d_lines"] += 1

        stats["total_units_cedis"] = round(stats["total_units_cedis"], 2)
        stats["total_units_floor"] = round(stats["total_units_floor"], 2)
        stats["total_units_store_warehouse"] = round(stats["total_units_store_warehouse"], 2)
        stats["total_units_reserved"] = round(stats["total_units_reserved"], 2)

        finished_at = now_iso()
        summary = {
            "status": "ok" if not errors else "partial",
            "mode": "solo_lectura",
            "started_at": started_at,
            "finished_at": finished_at,
            "elapsed_sec": round(time.monotonic() - t0, 2),
            "triggered_by": triggered_by,
            "stats": stats,
            "sources": {
                "smuebleria": {
                    "connected": sm_data is not None,
                    "raw_xml_rows": (sm_data or {}).get("raw_xml_rows", 0),
                    "excluded_branch_rows": (sm_data or {}).get("excluded_branch_rows", 0),
                    "distinct_skus": (sm_data or {}).get("distinct_skus", 0),
                    "elapsed_sec": (sm_data or {}).get("elapsed_sec", 0),
                },
                "lppt": {
                    "connected": lppt_data is not None,
                    "principal_rows": ((lppt_data or {}).get("purchase_orders") or {}).get("rows_count", 0),
                    "price_list_skus": (lppt_data or {}).get("price_list_count", 0),
                    "csv_metadata_skus": (lppt_data or {}).get("csv_metadata_count", 0),
                    "elapsed_sec": (lppt_data or {}).get("elapsed_sec", 0),
                },
                "photos": {
                    "github_files": photo_status.get("indexed_files", 0),
                    "github_keys": photo_status.get("indexed_keys", 0),
                    "local_cotizacion_files": photo_status.get("local_indexed_files", 0),
                    "local_cotizacion_skus": photo_status.get("local_indexed_skus", 0),
                    "drive_files": photo_status.get("drive_indexed_files", 0),
                    "drive_skus": photo_status.get("drive_indexed_skus", 0),
                },
                "odoo19": {
                    "status": odoo_snapshot.get("status", "sin_credenciales"),
                    "connected": bool(odoo_snapshot.get("connected")),
                },
            },
            "errors": errors,
        }

        conn.execute(
            "INSERT INTO sync_runs (started_at, finished_at, status, triggered_by, summary_json) VALUES (?, ?, ?, ?, ?)",
            (started_at, finished_at, summary["status"], triggered_by, json.dumps(summary, ensure_ascii=False)),
        )
        record_audit(
            conn,
            user={"id": None, "username": triggered_by, "role": "sistema"},
            entity_type="sync",
            field_name="live_extract_readonly",
            old_value="",
            new_value=f"{stats['products_synced']} productos, {stats['lppt_po_lines']} líneas OC",
            reason="Extracción en solo lectura desde SMueblería, LPPT y bancos de fotos",
        )
        conn.commit()
        return summary
    finally:
        conn.close()


def get_connections_status(conn: Optional[sqlite3.Connection] = None) -> Dict[str, Any]:
    """Devuelve el estado de todas las conexiones de solo lectura y del modo sandbox local."""
    sm = get_smuebleria_client()
    lppt = get_lppt_client()
    odoo_ro = get_odoo_readonly_client()
    photos = get_photo_index().get_status()
    sandbox = get_odoo_adapter().get_status(conn)

    last_run: Optional[Dict[str, Any]] = None
    active_products_count = 0
    if conn is not None:
        try:
            row = conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
            if row:
                last_run = {
                    "id": row["id"],
                    "started_at": row["started_at"],
                    "finished_at": row["finished_at"],
                    "status": row["status"],
                    "triggered_by": row["triggered_by"],
                    "summary": json.loads(row["summary_json"] or "{}"),
                }
            active_products_count = int(
                conn.execute("SELECT COUNT(*) FROM products WHERE archived = 0").fetchone()[0]
            )
        except sqlite3.OperationalError:
            pass

    last_sources = (last_run.get("summary") or {}).get("sources", {}) if last_run else {}
    last_finished = last_run.get("finished_at") if last_run else None
    sm_last = last_sources.get("smuebleria") or {}
    lppt_last = last_sources.get("lppt") or {}

    try:
        lppt_csv_avail = bool(lppt.csv_path and lppt.csv_path.is_file())
    except OSError:
        lppt_csv_avail = False
    drive_info = photos.get("drive_photos") or {}

    return {
        "readonly_external_extraction": True,
        "external_writes_allowed": False,
        "sandbox_writes": sandbox,
        "active_products_in_db": active_products_count,
        "last_sync_run": last_run,
        "connections": {
            "smuebleria": {
                "name": "SMueblería ERP",
                "mode": "solo_lectura",
                "credentials_available": sm.has_credentials(),
                "status": (
                    "conectado"
                    if sm_last.get("connected")
                    else ("listo" if sm.has_credentials() else "sin_credenciales")
                ),
                "last_sync_at": last_finished if sm_last.get("connected") else None,
                "distinct_skus": sm_last.get("distinct_skus", 0),
                "operation": "ObtenerProductosInventariosSucursalesTodos",
                "writes_blocked": True,
            },
            "lppt_sheets": {
                "name": "LPPT PROVEDORES (Google Sheets + CSV)",
                "mode": "solo_lectura",
                "scope": "https://www.googleapis.com/auth/spreadsheets.readonly",
                "credentials_available": lppt.has_credentials(),
                "csv_available": lppt_csv_avail,
                "status": (
                    "conectado"
                    if lppt_last.get("connected")
                    else ("listo" if lppt.has_credentials() else "sin_credenciales")
                ),
                "last_sync_at": last_finished if lppt_last.get("connected") else None,
                "principal_rows": lppt_last.get("principal_rows", 0),
                "price_list_skus": lppt_last.get("price_list_skus", 0),
                "csv_metadata_skus": lppt_last.get("csv_metadata_skus", 0),
                "writes_blocked": True,
            },
            "github_photos": {
                "name": "GitHub MCP-REPOCITORIO (fotos)",
                "mode": "solo_lectura",
                "repo": photos["repo"],
                "indexed_files": photos["indexed_files"],
                "indexed_keys": photos["indexed_keys"],
                "keys_with_finish": photos["keys_with_finish"],
                "last_sync_at": photos["last_sync_at"],
                "status": "conectado" if photos["indexed_files"] > 0 else ("error" if photos["last_error"] else "pendiente"),
                "writes_blocked": True,
            },
            "cotizacion_photos": {
                "name": "Carpeta local Cotizacipón (fallback RAM)",
                "mode": "solo_lectura",
                "available": photos["local_fallback_available"],
                "indexed_files": photos["local_indexed_files"],
                "indexed_skus": photos["local_indexed_skus"],
                "last_scan_at": photos["local_last_scan_at"],
                "status": "conectado" if photos["local_indexed_files"] > 0 else ("listo" if photos["local_fallback_available"] else "no_disponible"),
                "writes_blocked": True,
            },
            "drive_photos": {
                "name": "Google Drive Cotizacipón (nube RAM)",
                "mode": "solo_lectura",
                "scope": drive_info.get("scope", "https://www.googleapis.com/auth/drive.readonly"),
                "configured": bool(drive_info.get("configured")),
                "indexed_files": int(drive_info.get("indexed_files", 0)),
                "indexed_skus": int(drive_info.get("indexed_skus", 0)),
                "last_scan_at": drive_info.get("last_scan_at"),
                "status": drive_info.get("status", "sin_credenciales"),
                "writes_blocked": True,
            },
            "odoo19": odoo_ro.get_status(),
        },
    }
