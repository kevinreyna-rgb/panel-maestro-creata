"""Orquestador de extracción 100% SOLO LECTURA hacia `panel_maestro/data/panel_maestro.db`.

Conecta y extrae datos reales sin modificar absolutamente nada en los sistemas externos
y SIN inventar ningún dato faltante ("Si no tienes la información no lo llenes"):
1. SMueblería ERP (100% SOLO LECTURA):
   - `ObtenerProductosInventariosSucursalesTodos` (catálogo + existencias por Piso/Bodega/CEDIS/no vendibles).
   - `ObtenerReporteListaPrecios` (~20,593 SKUs con precio de lista, costo y descuento).
   - `ObtenerReporteProductosVentas` (histórico real de ventas 24 meses por partida, convertido ÷ 1.16 sin IVA).
2. LPPT PROVEDORES (Google Sheets scope `spreadsheets.readonly`: `Principal` + `Lista de precio`)
   y `G:\\Mi unidad\\PROYECTOS FINALES\\LPPT\\sheet_data.csv` (solo lectura, omitido limpiamente en nube).
3. Fotos (100% SOLO LECTURA, 0 copias en disco):
   - Fuente principal: Google Drive `Cotizacipón` (`1OZIssxbDxu001aO_iLeyvWHaHnWlqDmg`, `drive.readonly`, índice en RAM).
   - Fallback local (solo cuando no hay credenciales Google): carpeta local `Cotizacipón` (índice en RAM).
4. Odoo 19: mantenido desconectado en modo sandbox hasta que el usuario indique credenciales.

Conserva siempre `users`, `parameters`, `store_capacities`, `saved_views` y la tabla
inalterable `audit_log`; purga cualquier dato ficticio heredado de `seed_data.py`.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
import unicodedata
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from connectors.lppt_readonly import get_lppt_client
from connectors.mcp_repositorio_readonly import get_mcp_repositorio_client
from connectors.odoo_adapter import get_odoo_adapter
from connectors.odoo_readonly import get_odoo_readonly_client
from connectors.smuebleria_readonly import (
    canonicalize_category,
    get_smuebleria_client,
    parse_modelo_siglas,
)
from db import (
    ensure_paso2_defaults,
    get_connection,
    get_param,
    init_db,
    load_parameters_map,
    now_iso,
    today_iso,
)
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

DEMO_USERNAMES_SET = frozenset(
    {"direccion", "compras", "comercial", "tienda_pc", "tienda_col", "almacen", "admin", "asesor"}
)


def _clean_supplier_name(raw: str) -> str:
    name = " ".join((raw or "").strip().split())
    if not name:
        return "Sin proveedor"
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


def bootstrap_structural_data(conn: sqlite3.Connection) -> Dict[str, int]:
    """Inicializa ÚNICAMENTE estructura base (tiendas, ubicaciones, capacidades OA p.23,
    parámetros editables y vistas por rol), SIN crear ningún producto, venta ni dato ficticio.
    """
    from seed_data import _seed_parameters, _seed_stores_and_locations

    now = now_iso()
    store_ids, loc_ids = _seed_stores_and_locations(conn, now)
    _seed_parameters(conn, now)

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

    if conn.execute("SELECT COUNT(*) FROM saved_views").fetchone()[0] == 0:
        default_views = [
            ("Vista Dirección — Control ejecutivo", None, "direccion", 1, {"blocks": ["producto", "inventario", "resurtido", "precio"], "filters": {}}),
            ("Vista Compras — Ciclo de resurtido", None, "compras", 1, {"blocks": ["producto", "venta", "inventario", "resurtido"], "filters": {}}),
            ("Vista Comercial — Exhibición y descuentos", None, "gerente_comercial", 1, {"blocks": ["producto", "exhibicion", "venta", "precio"], "filters": {}}),
            ("Vista Gerente de tienda — Mi piso", None, "gerente_tienda", 1, {"blocks": ["producto", "exhibicion", "venta", "inventario"], "filters": {}}),
            ("Solo rojos prioritarios", None, None, 0, {"blocks": ["producto", "inventario", "resurtido", "precio"], "filters": {"only_red": True}}),
            ("Sin exhibir", None, None, 0, {"blocks": ["producto", "exhibicion", "inventario"], "filters": {"unexhibited_only": True}, "sort_by": "days_without_display", "sort_dir": "desc"}),
        ]
        for vname, owner, role_scope, is_def, cfg in default_views:
            conn.execute(
                """
                INSERT INTO saved_views (name, owner_user_id, role_scope, is_default, config_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (vname, owner, role_scope, is_def, json.dumps(cfg, ensure_ascii=False), now, now),
            )

    ensure_paso2_defaults(conn)

    rows = conn.execute("SELECT id, code FROM locations").fetchall()
    return {r["code"]: int(r["id"]) for r in rows}


GENERIC_PEAK_MODEL_NAMES = frozenset(
    {
        "",
        "sin modelo",
        "accesorio",
        "accesorios",
        "relleno",
        "especial",
        "cojin",
        "cojines",
        "varios",
        "generico",
        "producto especial",
        "decorativo",
        "figura decorativa",
    }
)


def purge_synthetic_demo_data(
    conn: sqlite3.Connection,
    *,
    odoo_connected: bool = False,
) -> Dict[str, int]:
    """Purga todos los datos ficticios heredados de `seed_data.py` sin tocar `audit_log` ni datos reales."""
    purged: Dict[str, int] = {}
    demo_list = sorted(DEMO_USERNAMES_SET)
    ph_demo = ",".join("?" for _ in demo_list)

    # Detectar marca de tiempo del seed inicial (si existió en esta BD)
    seed_row = conn.execute(
        """
        SELECT substr(created_at, 1, 16) AS ts
        FROM audit_log
        WHERE entity_type = 'system' AND field_name = 'seed_inicial'
        ORDER BY id ASC LIMIT 1
        """
    ).fetchone()
    seed_ts_prefix: Optional[str] = seed_row["ts"] if seed_row else None

    # IDs con ediciones reales en bitácora (jamás sobrescribir trabajo real de usuarios)
    real_edited_pids = {
        int(r[0])
        for r in conn.execute(
            f"""
            SELECT DISTINCT product_id FROM audit_log
            WHERE product_id IS NOT NULL
              AND LOWER(username) NOT IN ({ph_demo})
              AND LOWER(username) NOT IN ('sistema', 'verificacion_ro', 'cloud_startup')
            """,
            tuple(demo_list),
        ).fetchall()
    }
    real_edited_sids = {
        int(r[0])
        for r in conn.execute(
            f"""
            SELECT DISTINCT entity_id FROM audit_log
            WHERE entity_type = 'supplier' AND entity_id IS NOT NULL
              AND LOWER(username) NOT IN ({ph_demo})
              AND LOWER(username) NOT IN ('sistema', 'verificacion_ro', 'cloud_startup')
            """,
            tuple(demo_list),
        ).fetchall()
    }

    # 1. Identificar productos archivados y usuarios demo
    archived_pids = [
        int(r[0])
        for r in conn.execute("SELECT id FROM products WHERE archived = 1").fetchall()
    ]
    demo_uids = [
        int(r[0])
        for r in conn.execute(
            f"SELECT id FROM users WHERE LOWER(username) IN ({ph_demo})",
            tuple(demo_list),
        ).fetchall()
    ]

    # 2. Suplentes ficticios creados por seed (ligados a usuarios demo)
    if demo_uids:
        ph_u = ",".join("?" for _ in demo_uids)
        cur = conn.execute(
            f"DELETE FROM approval_delegates WHERE delegator_user_id IN ({ph_u}) OR delegate_user_id IN ({ph_u}) OR LOWER(created_by) IN ({ph_demo})",
            tuple(demo_uids) + tuple(demo_uids) + tuple(demo_list),
        )
        purged["approval_delegates"] = cur.rowcount

    # 3. Lotes de descuentos, propuestas de pedido e intercambios ficticios de seed
    fake_batches = [
        int(r[0])
        for r in conn.execute(
            f"SELECT id FROM discount_batches WHERE odoo_pricelist_ref = 'SANDBOX-PL-0000' OR LOWER(created_by) IN ({ph_demo})",
            tuple(demo_list),
        ).fetchall()
    ]
    if fake_batches:
        ph_b = ",".join("?" for _ in fake_batches)
        c1 = conn.execute(f"DELETE FROM discount_batch_lines WHERE batch_id IN ({ph_b})", tuple(fake_batches))
        c2 = conn.execute(f"DELETE FROM discount_batches WHERE id IN ({ph_b})", tuple(fake_batches))
        purged["discount_batch_lines"] = c1.rowcount
        purged["discount_batches"] = c2.rowcount

    fake_props = [
        int(r[0])
        for r in conn.execute(
            f"SELECT id FROM order_proposals WHERE LOWER(COALESCE(submitted_by, '')) IN ({ph_demo})",
            tuple(demo_list),
        ).fetchall()
    ]
    if fake_props:
        ph_pr = ",".join("?" for _ in fake_props)
        c1 = conn.execute(f"DELETE FROM order_proposal_lines WHERE proposal_id IN ({ph_pr})", tuple(fake_props))
        c2 = conn.execute(f"DELETE FROM order_proposals WHERE id IN ({ph_pr})", tuple(fake_props))
        purged["order_proposal_lines"] = c1.rowcount
        purged["order_proposals"] = c2.rowcount

    fake_exch = [
        int(r[0])
        for r in conn.execute(
            f"SELECT id FROM exchange_requests WHERE LOWER(created_by) IN ({ph_demo})",
            tuple(demo_list),
        ).fetchall()
    ]
    if fake_exch:
        ph_ex = ",".join("?" for _ in fake_exch)
        c1 = conn.execute(f"DELETE FROM exchange_request_lines WHERE request_id IN ({ph_ex})", tuple(fake_exch))
        c2 = conn.execute(f"DELETE FROM exchange_requests WHERE id IN ({ph_ex})", tuple(fake_exch))
        purged["exchange_request_lines"] = c1.rowcount
        purged["exchange_requests"] = c2.rowcount

    # 4. Comentarios/tareas, notificaciones sin stock, sandbox, comunicados, feedback, excepciones, sets, características demo
    if demo_uids:
        ph_u = ",".join("?" for _ in demo_uids)
        c_ct = conn.execute(
            f"DELETE FROM comments_tasks WHERE author_id IN ({ph_u}) OR assignee_id IN ({ph_u})",
            tuple(demo_uids) + tuple(demo_uids),
        )
        purged["comments_tasks"] = c_ct.rowcount

    for tbl, col in (
        ("stockout_notifications", "reported_by"),
        ("sandbox_odoo_documents", "created_by"),
        ("communications", "created_by"),
        ("analysis_feedback", "username"),
        ("product_store_exceptions", "created_by"),
        ("characteristics_catalog", "created_by"),
    ):
        cur = conn.execute(f"DELETE FROM {tbl} WHERE LOWER(COALESCE({col}, '')) IN ({ph_demo})", tuple(demo_list))
        if cur.rowcount:
            purged[tbl] = purged.get(tbl, 0) + cur.rowcount

    c_sets = conn.execute(
        "DELETE FROM product_set_memberships WHERE set_number IN ('SET-GAL-01', 'SET-POR-01', 'SET-KAM-01')"
    )
    if c_sets.rowcount:
        purged["product_set_memberships"] = c_sets.rowcount

    # Ventas sintéticas de seed (`source = 'historico'`, y `source = 'odoo'` mientras Odoo siga desconectado)
    if not odoo_connected:
        c_sh_src = conn.execute("DELETE FROM sales_history WHERE source IN ('historico', 'odoo')")
    else:
        c_sh_src = conn.execute("DELETE FROM sales_history WHERE source = 'historico'")
    if c_sh_src.rowcount:
        purged["sales_history_synthetic"] = c_sh_src.rowcount

    c_pk_pat = conn.execute(
        "DELETE FROM sales_peaks WHERE folio LIKE 'FAC-2026-900%' OR folio LIKE 'MES-ATIPICO-%'"
    )
    if c_pk_pat.rowcount:
        purged["sales_peaks_synthetic"] = c_pk_pat.rowcount

    if archived_pids:
        ph_p = ",".join("?" for _ in archived_pids)
        for tbl in (
            "product_set_memberships",
            "product_store_exceptions",
            "daily_snapshots",
            "comments_tasks",
            "stockout_notifications",
            "analysis_feedback",
            "exhibition_reservations",
            "exchange_request_lines",
            "order_proposal_lines",
            "discount_batch_lines",
            "sales_history",
            "sales_peaks",
        ):
            if tbl == "exhibition_reservations":
                cur = conn.execute(
                    f"DELETE FROM {tbl} WHERE enter_product_id IN ({ph_p}) OR exit_product_id IN ({ph_p})",
                    tuple(archived_pids) + tuple(archived_pids),
                )
            elif tbl == "sales_history":
                # Nunca borrar ventas oficiales de Paso 2 (`source = 'paso2_ventas'`)
                cur = conn.execute(
                    f"DELETE FROM sales_history WHERE product_id IN ({ph_p}) AND source <> 'paso2_ventas'",
                    tuple(archived_pids),
                )
            else:
                cur = conn.execute(f"DELETE FROM {tbl} WHERE product_id IN ({ph_p})", tuple(archived_pids))
            if cur.rowcount:
                purged[tbl] = purged.get(tbl, 0) + cur.rowcount

    # Borrar snapshots sintéticos de seed (cualquier fecha anterior a hoy sin `sync_runs` real ese día)
    c_ds = conn.execute(
        """
        DELETE FROM daily_snapshots
        WHERE product_id IN (SELECT id FROM products WHERE archived = 1)
           OR (snapshot_date < ? AND NOT EXISTS (
               SELECT 1 FROM sync_runs
               WHERE status IN ('ok', 'partial')
                 AND substr(finished_at, 1, 10) = daily_snapshots.snapshot_date
           ))
        """,
        (today_iso(),),
    )
    if c_ds.rowcount:
        purged["daily_snapshots"] = purged.get("daily_snapshots", 0) + c_ds.rowcount

    # 5. Limpiar columnas heredadas de `seed_data.py` en productos reales que coincidieron por SKU con el seed
    #    (ej. first_exhibition_date, trial_start_date, rezagado_start_date, collection_name, characteristics_json,
    #     min_order_qty, order_multiple, replaces_product_id, photo_key), respetando ediciones reales en audit_log.
    seed_prod_candidates = conn.execute(
        """
        SELECT id FROM products
        WHERE archived = 0
          AND (
              photo_key IS NOT NULL
              OR (? IS NOT NULL AND substr(created_at, 1, 16) = ?)
          )
        """,
        (seed_ts_prefix, seed_ts_prefix),
    ).fetchall()
    # Proteger productos con historial real de kárdex 2024 / floor_tenure para no borrar first_exhibition_date
    kardex_protected_pids: set[int] = set()
    try:
        for r in conn.execute(
            "SELECT DISTINCT product_id FROM floor_display_events WHERE source = 'kardex_2024'"
        ).fetchall():
            kardex_protected_pids.add(int(r[0]))
        for r in conn.execute("SELECT DISTINCT product_id FROM floor_tenure").fetchall():
            kardex_protected_pids.add(int(r[0]))
    except sqlite3.OperationalError:
        pass
    reset_pids = [
        int(r["id"])
        for r in seed_prod_candidates
        if int(r["id"]) not in real_edited_pids and int(r["id"]) not in kardex_protected_pids
    ]
    if reset_pids:
        ph_r = ",".join("?" for _ in reset_pids)
        c_rst = conn.execute(
            f"""
            UPDATE products SET
                photo_key = NULL,
                supplier_sku = NULL,
                collection_name = '',
                min_order_qty = 1,
                order_multiple = 1,
                replaces_product_id = NULL,
                characteristics_json = '[]',
                set_number = NULL,
                set_role = NULL,
                set_qty_per_set = 1,
                is_modular = 0,
                modular_typical_config_json = NULL,
                simplified_min_qty = NULL,
                simplified_max_qty = NULL,
                first_exhibition_date = NULL,
                trial_start_date = NULL,
                rezagado_start_date = NULL,
                baja_date = NULL,
                baja_closing_note = NULL,
                pre_overstock_discount_pct = NULL,
                rezagado_clock_paused = 0,
                rezagado_clock_offset_days = 0,
                manual_order_qty = NULL,
                manual_order_qty_by = NULL,
                manual_order_qty_at = NULL,
                manual_order_reason = NULL,
                manual_discount_pct = NULL,
                manual_discount_by = NULL,
                manual_discount_at = NULL,
                manual_discount_reason = NULL,
                previous_performance_label = NULL,
                allowed_cities_json = '["Todas"]'
            WHERE id IN ({ph_r})
            """,
            tuple(reset_pids),
        )
        if c_rst.rowcount:
            purged["products_seed_fields_reset"] = c_rst.rowcount

    # Romper auto-referencias `replaces_product_id` hacia productos archivados antes de eliminarlos
    conn.execute(
        """
        UPDATE products SET replaces_product_id = NULL
        WHERE archived = 1
           OR replaces_product_id IN (SELECT id FROM products WHERE archived = 1)
        """
    )

    # 6. Eliminar productos sintéticos archivados que NO estén referenciados en `audit_log` ni operaciones reales
    c_pr = conn.execute(
        """
        DELETE FROM products
        WHERE archived = 1
          AND id NOT IN (SELECT DISTINCT product_id FROM audit_log WHERE product_id IS NOT NULL)
          AND id NOT IN (SELECT DISTINCT product_id FROM order_proposal_lines WHERE product_id IS NOT NULL)
          AND id NOT IN (SELECT DISTINCT product_id FROM discount_batch_lines WHERE product_id IS NOT NULL)
          AND id NOT IN (SELECT DISTINCT product_id FROM exchange_request_lines WHERE product_id IS NOT NULL)
          AND id NOT IN (SELECT DISTINCT product_id FROM purchase_order_lines WHERE product_id IS NOT NULL)
          AND id NOT IN (SELECT DISTINCT product_id FROM sales_history WHERE product_id IS NOT NULL)
          AND id NOT IN (SELECT DISTINCT replaces_product_id FROM products WHERE replaces_product_id IS NOT NULL)
        """
    )
    purged["products_archived_synthetic"] = c_pr.rowcount

    # 7. Limpiar campos sintéticos (freight_days, freight_pct, measured_lead_time_days, certified=true)
    #    en proveedores heredados de `seed_data.py` que coincidieron con proveedores reales, sin tocar ediciones reales
    if seed_ts_prefix:
        seed_sup_rows = conn.execute(
            "SELECT id FROM suppliers WHERE substr(created_at, 1, 16) = ?",
            (seed_ts_prefix,),
        ).fetchall()
        reset_sids = [int(r["id"]) for r in seed_sup_rows if int(r["id"]) not in real_edited_sids]
        if reset_sids:
            ph_s = ",".join("?" for _ in reset_sids)
            c_srst = conn.execute(
                f"""
                UPDATE suppliers SET
                    freight_days = NULL,
                    freight_pct = NULL,
                    measured_lead_time_days = NULL,
                    payment_advance_pct = 50.0,
                    payment_delivery_pct = 50.0,
                    payment_credit_pct = 0.0,
                    credit_days = 0,
                    payment_trigger_event = 'recepcion',
                    certified_fields_json = ?
                WHERE id IN ({ph_s})
                """,
                (json.dumps({"freight_pct": False, "freight_days": False, "payment_terms": False}),) + tuple(reset_sids),
            )
            if c_srst.rowcount:
                purged["suppliers_seed_fields_reset"] = c_srst.rowcount

    # 8. Eliminar proveedores sintéticos no usados por ningún producto ni orden de compra real
    #    (preservar siempre proveedores oficiales Paso 2 activos, incl. los 3 tipo Servicio sin productos)
    c_sup = conn.execute(
        """
        DELETE FROM suppliers
        WHERE id NOT IN (SELECT DISTINCT supplier_id FROM products WHERE supplier_id IS NOT NULL)
          AND id NOT IN (SELECT DISTINCT supplier_id FROM purchase_orders WHERE supplier_id IS NOT NULL)
          AND id NOT IN (SELECT DISTINCT supplier_id FROM order_proposal_lines WHERE supplier_id IS NOT NULL)
          AND NOT (active = 1 AND sales_system_name IS NOT NULL)
        """
    )
    purged["suppliers_unused_synthetic"] = c_sup.rowcount

    # 9. Eliminar subcategorías de Top huérfanas sin ningún producto asociado
    c_sub = conn.execute(
        """
        DELETE FROM top_subcategories
        WHERE id NOT IN (SELECT DISTINCT top_subcategory_id FROM products WHERE top_subcategory_id IS NOT NULL)
        """
    )
    if c_sub.rowcount:
        purged["top_subcategories_unused"] = c_sub.rowcount

    # 10. Si existen usuarios reales activos, asegurar demo users desactivados (o borrar los no referenciados en audit_log)
    real_users_cnt = int(
        conn.execute("SELECT COUNT(*) FROM users WHERE active = 1 AND username LIKE '%@%'").fetchone()[0]
    )
    if real_users_cnt > 0 and demo_uids:
        ph_u = ",".join("?" for _ in demo_uids)
        conn.execute(f"UPDATE users SET active = 0 WHERE id IN ({ph_u}) AND active = 1", tuple(demo_uids))
        c_du = conn.execute(
            f"""
            DELETE FROM users
            WHERE id IN ({ph_u})
              AND id NOT IN (SELECT DISTINCT user_id FROM audit_log WHERE user_id IS NOT NULL)
              AND id NOT IN (SELECT DISTINCT owner_user_id FROM saved_views WHERE owner_user_id IS NOT NULL)
              AND id NOT IN (SELECT DISTINCT author_id FROM comments_tasks WHERE author_id IS NOT NULL)
              AND id NOT IN (SELECT DISTINCT assignee_id FROM comments_tasks WHERE assignee_id IS NOT NULL)
              AND id NOT IN (SELECT DISTINCT delegator_user_id FROM approval_delegates)
              AND id NOT IN (SELECT DISTINCT delegate_user_id FROM approval_delegates)
            """,
            tuple(demo_uids),
        )
        if c_du.rowcount:
            purged["demo_users_deleted"] = c_du.rowcount

    return {k: v for k, v in purged.items() if v > 0}


def _ensure_supplier(conn: sqlite3.Connection, raw_name: str, now: str, cache: Dict[str, int]) -> int:
    clean_name = _clean_supplier_name(raw_name)
    key = clean_name.lower()
    if key in cache:
        return cache[key]

    existing = conn.execute(
        """
        SELECT id FROM suppliers
        WHERE LOWER(name) = LOWER(?)
           OR LOWER(COALESCE(sales_system_name, '')) = LOWER(?)
        ORDER BY active DESC, id ASC
        LIMIT 1
        """,
        (clean_name, clean_name),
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

    # Sin inventar días ni % de flete ni tiempo de entrega medido (quedan NULL / sin certificar)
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


def enrich_existing_products_from_mcp(
    conn: sqlite3.Connection,
    mcp_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, int]:
    """Enriquece de forma 100% no destructiva ÚNICAMENTE campos faltantes de los productos reales
    activos existentes en `conn` desde `MCP-REPOCITORIO` (sin archivar ni sobrescribir datos de
    SMueblería/LPPT ni ediciones reales en `audit_log`)."""
    data = mcp_data if mcp_data is not None else get_mcp_repositorio_client().fetch_mcp_catalog(force=False)
    mcp_by_sku: Dict[str, Dict[str, Any]] = (data or {}).get("by_sku", {})
    mcp_compact_index: Dict[str, str] = (data or {}).get("compact_index", {})

    counts = {
        "mcp_matched_skus": 0,
        "mcp_enriched_dimensions": 0,
        "mcp_enriched_cbm": 0,
        "mcp_enriched_model_name": 0,
        "mcp_enriched_collection_name": 0,
        "mcp_enriched_characteristics": 0,
        "mcp_enriched_modular_sets": 0,
        "mcp_enriched_cost": 0,
        "mcp_enriched_list_price": 0,
    }
    if not mcp_by_sku:
        return counts

    params_map = load_parameters_map(conn)
    iva_rate = float(get_param(params_map, "iva_rate", default=0.16) or 0.16)
    iva_divisor = 1.0 + iva_rate  # 1.16 por defecto (PM Sec. 16 p. 24 y Sec. 21.5)
    now = now_iso()

    user_edited_fields: Dict[int, set[str]] = defaultdict(set)
    for erow in conn.execute(
        """
        SELECT DISTINCT product_id, field_name
        FROM audit_log
        WHERE product_id IS NOT NULL
          AND entity_type = 'product'
          AND LOWER(username) NOT IN ('sistema', 'seed_inicial', 'live_sync', 'cloud_startup')
        """
    ).fetchall():
        user_edited_fields[int(erow["product_id"])].add(str(erow["field_name"] or ""))

    rows = conn.execute(
        """
        SELECT id, sku, dimensions, cbm, model_name, collection_name,
               cost, list_price, characteristics_json, set_number, certified_fields_json
        FROM products
        WHERE archived = 0
        """
    ).fetchall()
    new_char_catalog_names: set[str] = set()

    for r in rows:
        pid = int(r["id"])
        sku_up = str(r["sku"] or "").strip().upper()
        mcp = mcp_by_sku.get(sku_up)
        if mcp is None and mcp_compact_index:
            comp_k = re.sub(r"[^A-Z0-9]", "", sku_up)
            mapped_sk = mcp_compact_index.get(comp_k)
            if mapped_sk:
                mcp = mcp_by_sku.get(mapped_sk)
        if mcp is None:
            continue
        counts["mcp_matched_skus"] += 1
        edited_f = user_edited_fields.get(pid, set())

        updates: Dict[str, Any] = {}
        try:
            cert = json.loads(r["certified_fields_json"] or "{}")
            if not isinstance(cert, dict):
                cert = {}
        except Exception:
            cert = {}
        cert_changed = False

        if not (r["dimensions"] or "").strip() and mcp.get("dimensions") and "dimensions" not in edited_f:
            updates["dimensions"] = str(mcp["dimensions"])
            counts["mcp_enriched_dimensions"] += 1
        if r["cbm"] is None and mcp.get("cbm") is not None and "cbm" not in edited_f:
            updates["cbm"] = float(mcp["cbm"])
            cert["cbm"] = True
            cert_changed = True
            counts["mcp_enriched_cbm"] += 1
        if not (r["model_name"] or "").strip() and mcp.get("model_name") and "model_name" not in edited_f:
            updates["model_name"] = str(mcp["model_name"])
            counts["mcp_enriched_model_name"] += 1
        if not (r["collection_name"] or "").strip() and mcp.get("collection_name") and "collection_name" not in edited_f:
            updates["collection_name"] = str(mcp["collection_name"])
            counts["mcp_enriched_collection_name"] += 1
        if float(r["cost"] or 0.0) <= 0 and mcp.get("cost_with_iva") and float(mcp["cost_with_iva"]) > 0 and "cost" not in edited_f:
            updates["cost"] = round(float(mcp["cost_with_iva"]) / iva_divisor, 2)
            cert["cost"] = True
            cert_changed = True
            counts["mcp_enriched_cost"] += 1
        if float(r["list_price"] or 0.0) <= 0 and mcp.get("list_price_with_iva") and float(mcp["list_price_with_iva"]) > 0 and "list_price" not in edited_f:
            updates["list_price"] = round(float(mcp["list_price_with_iva"]) / iva_divisor, 2)
            cert["list_price"] = True
            cert_changed = True
            counts["mcp_enriched_list_price"] += 1

        mcp_chars = mcp.get("characteristics") or []
        if mcp_chars and (r["characteristics_json"] or "[]").strip() in ("", "[]") and "characteristics_json" not in edited_f:
            updates["characteristics_json"] = json.dumps(mcp_chars, ensure_ascii=False)
            counts["mcp_enriched_characteristics"] += 1
            for tag in mcp_chars:
                new_char_catalog_names.add(str(tag))

        if cert_changed:
            updates["certified_fields_json"] = json.dumps(cert, ensure_ascii=False)

        if updates:
            set_clause = ", ".join(f"{col} = ?" for col in updates)
            conn.execute(f"UPDATE products SET {set_clause} WHERE id = ?", tuple(updates.values()) + (pid,))

        mcp_set = mcp.get("set_number")
        if mcp_set and not (r["set_number"] or "").strip() and "set_number" not in edited_f and "set_role" not in edited_f:
            set_role = (mcp.get("set_role") or "")[:120]
            set_qty = max(1, int(mcp.get("set_qty_per_set") or 1))
            is_mod = 1 if mcp.get("is_modular") else 0
            mod_cfg_json = (
                json.dumps(mcp["modular_typical_config"], ensure_ascii=False)
                if mcp.get("modular_typical_config")
                else None
            )
            conn.execute(
                """
                UPDATE products
                SET set_number = ?, set_role = ?, set_qty_per_set = ?,
                    is_modular = ?, modular_typical_config_json = ?
                WHERE id = ?
                """,
                (mcp_set, set_role, set_qty, is_mod, mod_cfg_json, pid),
            )
            conn.execute(
                """
                INSERT INTO product_set_memberships (set_number, product_id, role, qty_per_set)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(set_number, product_id) DO UPDATE SET
                    role = excluded.role,
                    qty_per_set = excluded.qty_per_set
                """,
                (mcp_set, pid, set_role, set_qty),
            )
            counts["mcp_enriched_modular_sets"] += 1

    if new_char_catalog_names:
        conn.executemany(
            """
            INSERT OR IGNORE INTO characteristics_catalog (
                name, description, active, created_by, created_at
            ) VALUES (?, 'Enriquecida en solo lectura desde MCP-REPOCITORIO', 1, 'mcp_repositorio', ?)
            """,
            [(cname, now) for cname in sorted(new_char_catalog_names)],
        )

    return counts


def _resolve_supplier_id_paso2_safe(
    conn: sqlite3.Connection,
    raw_name: str,
    now: str,
    sup_by_key: Dict[str, int],
) -> int:
    """Empata proveedor existente por `name` o `sales_system_name` (conservando los 69 oficiales activos).
    Si es un proveedor fuera del catálogo oficial Paso 2, lo crea con `active = 0` y `conditions_status = 'Pendiente'`
    sin inventar porcentajes ni moneda."""
    clean = " ".join((raw_name or "").strip().split()) or "Sin proveedor"
    key = clean.lower()
    if key in sup_by_key:
        return sup_by_key[key]

    row = conn.execute(
        """
        SELECT id FROM suppliers
        WHERE LOWER(TRIM(name)) = LOWER(?)
           OR LOWER(TRIM(COALESCE(sales_system_name, ''))) = LOWER(?)
        ORDER BY active DESC, id ASC LIMIT 1
        """,
        (clean, clean),
    ).fetchone()
    if row:
        sid = int(row["id"])
        sup_by_key[key] = sid
        return sid

    base = re.sub(r"[^A-Z0-9]", "", clean.upper())[:10] or "PROV"
    code = base
    n = 1
    while conn.execute("SELECT 1 FROM suppliers WHERE code = ?", (code,)).fetchone():
        n += 1
        code = f"{base[:8]}{n:02d}"

    cur = conn.execute(
        """
        INSERT INTO suppliers (
            code, name, sales_system_name, supplier_type, origin, currency,
            freight_days, freight_pct, payment_advance_pct, payment_delivery_pct,
            payment_credit_pct, credit_days, payment_trigger_event,
            conditions_status, freight_certified, container_cbm_capacity,
            certified_fields_json, notes, active, created_at
        ) VALUES (?, ?, ?, 'Producto', NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, 'Pendiente', 0, 68.0, '{}', '', 0, ?)
        """,
        (code, clean, clean, now),
    )
    sid = int(cur.lastrowid)
    sup_by_key[key] = sid
    return sid


def apply_lppt_to_existing_db(
    conn: sqlite3.Connection,
    lppt_data: Optional[Dict[str, Any]] = None,
    *,
    iva_divisor: Optional[float] = None,
) -> Dict[str, int]:
    """Aplica de forma 100% SOLO LECTURA y NO DESTRUCTIVA la información oficial de LPPT PROVEDORES
    (`Principal` OC abiertas + `Lista de precio` + `sheet_data.csv` si existe localmente) sobre la BD existente.

    - Respeta los 69 proveedores oficiales activos de Paso 2 (0 condiciones inventadas).
    - Respeta las ventas históricas de Paso 2 y las ediciones auditadas de usuarios.
    - Reemplaza únicamente las OC abiertas provenientes de `lppt_readonly` (conservando borradores/OC manuales).
    - Enriquece únicamente campos faltantes (`cost`, `list_price`, `cbm`, `production_days`, `dimensions`,
      `model_name`, `catalog_subcategory`) sin inventar ningún valor faltante.
    """
    data = lppt_data if lppt_data is not None else get_lppt_client().fetch_all()
    if not data:
        return {}

    now = now_iso()
    today_dt = datetime.now().date()
    if iva_divisor is None:
        params_map = load_parameters_map(conn)
        iva_rate = float(get_param(params_map, "iva_rate", default=0.16))
        iva_divisor = 1.0 + (iva_rate if iva_rate < 1.0 else iva_rate / 100.0)

    lppt_orders_list: List[Dict[str, Any]] = ((data.get("purchase_orders") or {}).get("orders")) or []
    lppt_price_list: Dict[str, Dict[str, Any]] = data.get("price_list") or {}
    lppt_csv_meta: Dict[str, Dict[str, Any]] = data.get("csv_metadata") or {}

    counts: Dict[str, int] = {
        "lppt_po_headers": 0,
        "lppt_po_lines": 0,
        "lppt_po_inventory_lines": 0,
        "lppt_po_customer_lines": 0,
        "lppt_po_overdue_lines": 0,
        "lppt_po_overdue_90d_lines": 0,
        "lppt_po_without_promised_date": 0,
        "lppt_pricelist_total_skus": len(lppt_price_list),
        "lppt_matched_pricelist_skus": 0,
        "lppt_enriched_list_price": 0,
        "lppt_enriched_cost": 0,
        "lppt_enriched_cbm": 0,
        "lppt_enriched_production_days": 0,
        "lppt_enriched_dimensions": 0,
        "lppt_enriched_model_name": 0,
        "lppt_enriched_subcategory": 0,
        "lppt_created_po_products": 0,
    }

    # Cache de proveedores existentes (name + sales_system_name)
    sup_by_key: Dict[str, int] = {}
    for srow in conn.execute("SELECT id, name, sales_system_name, active FROM suppliers ORDER BY active DESC, id ASC").fetchall():
        sid = int(srow["id"])
        for nm in (srow["name"], srow["sales_system_name"]):
            if nm and str(nm).strip():
                sup_by_key.setdefault(" ".join(str(nm).strip().split()).lower(), sid)

    # Campos editados manualmente por usuarios reales (jamás sobrescribir)
    demo_list = sorted(DEMO_USERNAMES_SET)
    ph_demo = ",".join("?" for _ in demo_list)
    edited_fields_by_pid: Dict[int, Set[str]] = defaultdict(set)
    for arow in conn.execute(
        f"""
        SELECT DISTINCT product_id, field_name
        FROM audit_log
        WHERE product_id IS NOT NULL
          AND LOWER(username) NOT IN ({ph_demo})
          AND LOWER(username) NOT IN ('sistema', 'verificacion_ro', 'cloud_startup', 'mcp_repositorio', 'lppt_readonly')
        """,
        tuple(demo_list),
    ).fetchall():
        edited_fields_by_pid[int(arow[0])].add(str(arow[1] or "").strip().lower())

    # Índice de CBM por pieza desde OC abiertas de LPPT (solo si viene CBM > 0)
    po_unit_cbm_by_sku: Dict[str, float] = {}
    po_sample_by_sku: Dict[str, Dict[str, Any]] = {}
    for o in lppt_orders_list:
        sk = (o.get("sku") or "").strip().upper()
        if not sk:
            continue
        po_sample_by_sku.setdefault(sk, o)
        if sk not in po_unit_cbm_by_sku and o.get("cbm_total") and o.get("qty_ordered"):
            unit_cbm = float(o["cbm_total"]) / float(o["qty_ordered"])
            if 0.001 <= unit_cbm <= 30.0:
                po_unit_cbm_by_sku[sk] = round(unit_cbm, 4)

    # 1. Enriquecer de forma no destructiva productos existentes con LPPT (`Lista de precio` + `sheet_data.csv` + `Principal`)
    sku_to_pid: Dict[str, int] = {}
    sku_to_cost: Dict[str, float] = {}
    top_sub_cache: Dict[str, int] = {}

    prod_rows = conn.execute(
        """
        SELECT id, sku, name, dimensions, category, catalog_subcategory, model_name,
               cost, list_price, cbm, production_days, certified_fields_json, status
        FROM products
        WHERE archived = 0
        """
    ).fetchall()

    for pr in prod_rows:
        pid = int(pr["id"])
        sku_up = (pr["sku"] or "").strip().upper()
        if not sku_up:
            continue
        sku_to_pid[sku_up] = pid
        sku_to_cost[sku_up] = float(pr["cost"] or 0.0)

        pl = lppt_price_list.get(sku_up)
        cm = lppt_csv_meta.get(sku_up)
        po_cbm = po_unit_cbm_by_sku.get(sku_up)
        if pl:
            counts["lppt_matched_pricelist_skus"] += 1
        if not pl and not cm and po_cbm is None:
            continue

        edited = edited_fields_by_pid.get(pid, set())
        updates: Dict[str, Any] = {}
        try:
            cert = json.loads(pr["certified_fields_json"] or "{}")
            if not isinstance(cert, dict):
                cert = {}
        except Exception:
            cert = {}
        cert_changed = False

        # Costo sin IVA solo si falta (<= 0)
        cur_cost = float(pr["cost"] or 0.0)
        if cur_cost <= 0 and "cost" not in edited:
            raw_c = float((pl or {}).get("cost") or 0.0) or float((cm or {}).get("cost") or 0.0)
            if raw_c > 0:
                new_cost = round(raw_c / iva_divisor, 2)
                updates["cost"] = new_cost
                sku_to_cost[sku_up] = new_cost
                cert["cost"] = True
                cert_changed = True
                counts["lppt_enriched_cost"] += 1

        # Precio de lista sin IVA solo si falta (<= 0)
        cur_lp = float(pr["list_price"] or 0.0)
        if cur_lp <= 0 and "list_price" not in edited:
            raw_p = float((pl or {}).get("list_price") or 0.0) or float((cm or {}).get("list_price") or 0.0)
            if raw_p > 0:
                updates["list_price"] = round(raw_p / iva_divisor, 2)
                cert["list_price"] = True
                cert_changed = True
                counts["lppt_enriched_list_price"] += 1

        # CBM solo si falta
        if pr["cbm"] is None and "cbm" not in edited:
            new_cbm = (cm or {}).get("cbm")
            if new_cbm is None and po_cbm is not None:
                new_cbm = po_cbm
            if new_cbm is not None and 0.001 <= float(new_cbm) <= 30.0:
                updates["cbm"] = round(float(new_cbm), 4)
                cert["cbm"] = True
                cert_changed = True
                counts["lppt_enriched_cbm"] += 1

        # Días de producción reales solo si falta y viene en LPPT CSV (nunca inventar)
        if pr["production_days"] is None and "production_days" not in edited:
            pd_val = (cm or {}).get("production_days")
            if pd_val is not None and int(pd_val) > 0:
                updates["production_days"] = int(pd_val)
                cert["production_days"] = True
                cert_changed = True
                counts["lppt_enriched_production_days"] += 1

        # Medidas solo si falta
        if not (pr["dimensions"] or "").strip() and "dimensions" not in edited:
            dim_val = ((cm or {}).get("dimensions") or "").strip()
            if dim_val:
                updates["dimensions"] = dim_val
                counts["lppt_enriched_dimensions"] += 1

        # Modelo solo si falta o es igual al SKU
        cur_mod = (pr["model_name"] or "").strip()
        if (not cur_mod or cur_mod.upper() == sku_up) and "model_name" not in edited:
            new_mod = ((pl or {}).get("model_name") or (cm or {}).get("model_name") or "").strip()
            if new_mod and new_mod.upper() != sku_up:
                updates["model_name"] = new_mod
                counts["lppt_enriched_model_name"] += 1

        # Subcategoría solo si falta
        if not (pr["catalog_subcategory"] or "").strip():
            new_sub = ((pl or {}).get("catalog_subcategory") or (cm or {}).get("catalog_subcategory") or "").strip()
            if new_sub:
                updates["catalog_subcategory"] = new_sub
                counts["lppt_enriched_subcategory"] += 1

        if updates:
            if cert_changed:
                updates["certified_fields_json"] = json.dumps(cert, ensure_ascii=False)
            final_cost = float(updates.get("cost", pr["cost"] or 0.0))
            final_lp = float(updates.get("list_price", pr["list_price"] or 0.0))
            if final_cost > 0 and final_lp > 0 and (pr["status"] or "") != "Sin definir":
                updates["onboarding_approved"] = 1
            set_clause = ", ".join(f"{k} = ?" for k in updates.keys())
            conn.execute(f"UPDATE products SET {set_clause} WHERE id = ?", (*updates.values(), pid))

    # 2. Crear registro mínimo SOLO para SKUs que aparezcan en OC abiertas de `Principal` y no existan aún
    for sk, po_sample in po_sample_by_sku.items():
        if sk in sku_to_pid:
            continue
        pl = lppt_price_list.get(sk) or {}
        cm = lppt_csv_meta.get(sk) or {}
        name = (pl.get("name") or po_sample.get("product_name") or cm.get("name") or sk).strip()
        raw_cat = (pl.get("catalog_subcategory") or cm.get("category") or cm.get("catalog_subcategory") or "").strip()
        cat = canonicalize_category(raw_cat, "", name)
        parsed = parse_modelo_siglas((pl.get("model_name") or cm.get("model_name") or "").strip(), fallback_name=name)
        model_name = parsed["clean_model"] or name[:40]
        status = parsed["status"]
        formats = parsed["formats"]
        is_top_manual = parsed["is_top_manual"]
        sup_id = _resolve_supplier_id_paso2_safe(
            conn,
            po_sample.get("supplier_name") or pl.get("supplier_name") or cm.get("supplier_name") or "Sin proveedor",
            now,
            sup_by_key,
        )
        raw_cost = float(pl.get("cost") or cm.get("cost") or 0.0)
        raw_lp = float(pl.get("list_price") or cm.get("list_price") or 0.0)
        cost_val = round(raw_cost / iva_divisor, 2) if raw_cost > 0 else 0.0
        lp_val = round(raw_lp / iva_divisor, 2) if raw_lp > 0 else 0.0
        cbm_val = cm.get("cbm") if cm.get("cbm") is not None else po_unit_cbm_by_sku.get(sk)
        prod_days = cm.get("production_days")
        dims = (cm.get("dimensions") or "").strip()
        top_sub_name = _infer_top_subcategory(cat, raw_cat, name)
        top_sub_id = _ensure_top_subcategory(conn, top_sub_name, cat, now, top_sub_cache)
        cert = {
            "cost": cost_val > 0,
            "list_price": lp_val > 0,
            "cbm": cbm_val is not None,
            "production_days": prod_days is not None,
            "status": status != "Sin definir",
            "min_order_qty": False,
        }
        cur = conn.execute(
            """
            INSERT INTO products (
                sku, supplier_sku, photo_key, name, dimensions, category,
                catalog_subcategory, top_subcategory_id, model_name, collection_name,
                supplier_id, cost, list_price, cbm, production_days,
                min_order_qty, order_multiple, status, allowed_formats_json,
                allowed_cities_json, is_top_manual, characteristics_json,
                created_at, current_discount_pct, onboarding_approved,
                certified_fields_json, archived
            ) VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, 1, 1, ?, ?, '["Todas"]', ?, '[]', ?, 0.0, ?, ?, 0)
            """,
            (
                sk,
                sk,
                name,
                dims,
                cat,
                raw_cat,
                top_sub_id,
                model_name,
                sup_id,
                cost_val,
                lp_val,
                cbm_val,
                prod_days,
                status,
                json.dumps(formats, ensure_ascii=False),
                is_top_manual,
                now,
                1 if (cost_val > 0 and lp_val > 0 and status != "Sin definir") else 0,
                json.dumps(cert, ensure_ascii=False),
            ),
        )
        new_pid = int(cur.lastrowid)
        sku_to_pid[sk] = new_pid
        sku_to_cost[sk] = cost_val
        counts["lppt_created_po_products"] += 1

    # 3. Reemplazar únicamente las OC abiertas provenientes de LPPT (`created_by = 'lppt_readonly'`)
    #    conservando cualquier OC o borrador creado manualmente dentro de la app.
    lppt_po_ids = [
        int(r[0])
        for r in conn.execute(
            "SELECT id FROM purchase_orders WHERE created_by = 'lppt_readonly' OR po_number LIKE 'LPPT-%'"
        ).fetchall()
    ]
    if lppt_po_ids:
        ph = ",".join("?" for _ in lppt_po_ids)
        conn.execute(f"DELETE FROM purchase_order_history WHERE po_id IN ({ph})", tuple(lppt_po_ids))
        conn.execute(f"DELETE FROM purchase_order_lines WHERE po_id IN ({ph})", tuple(lppt_po_ids))
        conn.execute(f"DELETE FROM purchase_orders WHERE id IN ({ph})", tuple(lppt_po_ids))

    po_groups: Dict[str, List[Dict[str, Any]]] = {}
    for o in lppt_orders_list:
        po_groups.setdefault(o["po_number"], []).append(o)

    for po_num, lines in po_groups.items():
        first = lines[0]
        sup_id = _resolve_supplier_id_paso2_safe(conn, first["supplier_name"], now, sup_by_key)
        order_date = first.get("order_date") or ""
        promised = first.get("promised_date") or ""  # Sin inventar fecha compromiso si falta en LPPT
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
        counts["lppt_po_headers"] += 1

        conn.execute(
            """
            INSERT INTO purchase_order_history (
                po_id, event_type, old_promised_date, new_promised_date,
                comment, created_by, created_at
            ) VALUES (?, 'created', NULL, ?, ?, 'lppt_readonly', ?)
            """,
            (po_id, promised or None, f"Extraída en solo lectura de LPPT PROVEDORES ({first['status']})", now),
        )

        days_overdue = 0
        if promised:
            try:
                prom_dt = datetime.strptime(promised, "%Y-%m-%d").date()
                days_overdue = (today_dt - prom_dt).days
            except ValueError:
                days_overdue = 0

        for l in lines:
            sk = (l.get("sku") or "").strip().upper()
            pid = sku_to_pid.get(sk)
            if not pid:
                continue
            qty_ord = float(l["qty_ordered"])
            qty_rec = min(qty_ord, float(l["qty_shipped"]))
            if l.get("amount") and qty_ord > 0:
                unit_cost = round((float(l["amount"]) / qty_ord) / iva_divisor, 2)
            else:
                unit_cost = float(sku_to_cost.get(sk) or 0.0)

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
            counts["lppt_po_lines"] += 1
            if l["is_for_customer_order"]:
                counts["lppt_po_customer_lines"] += 1
            else:
                counts["lppt_po_inventory_lines"] += 1
            if not promised:
                counts["lppt_po_without_promised_date"] += 1
            if days_overdue > 0:
                counts["lppt_po_overdue_lines"] += 1
            if days_overdue > 90:
                counts["lppt_po_overdue_90d_lines"] += 1

    return counts


def sync_all_sources(
    db_path: Optional[str | Path] = None,
    *,
    triggered_by: str = "sistema",
    include_local_photos: bool = True,
    include_github_photos: bool = True,
    include_drive_photos: bool = True,
    include_mcp_catalog: bool = True,
    include_sales_history: bool = True,
    sales_months: int = 24,
) -> Dict[str, Any]:
    """Ejecuta extracción real 100% SOLO LECTURA de SMueblería (catálogo, precios, inventario,
    histórico de ventas 24m), LPPT (OC abiertas, lista de precios, CSV) y bancos de fotos.

    NO inventa ningún dato faltante y purga cualquier dato ficticio de `seed_data.py`.
    Conserva `users`, `parameters`, `store_capacities`, `saved_views` y `audit_log` inalterable.
    """
    t0 = time.monotonic()
    started_at = now_iso()
    today = today_iso()
    today_dt = datetime.strptime(today, "%Y-%m-%d").date()

    path = init_db(db_path)
    conn = get_connection(path)
    try:
        loc_ids = bootstrap_structural_data(conn)
        store_by_code = {
            r["code"]: int(r["id"])
            for r in conn.execute("SELECT id, code FROM stores").fetchall()
        }
        params_map = load_parameters_map(conn)
        iva_rate = float(get_param(params_map, "iva_rate", default=0.16) or 0.16)
        iva_divisor = 1.0 + iva_rate  # 1.16 por defecto (PM Sec. 16 p. 24)

        errors: List[Dict[str, str]] = []

        # ------------------------------------------------------------------
        # 1. SMueblería (100% SOLO LECTURA: inventario + lista de precios + ventas 24m)
        # ------------------------------------------------------------------
        sm_data: Optional[Dict[str, Any]] = None
        sm_prices: Dict[str, Dict[str, Any]] = {}
        sm_sales_res: Optional[Dict[str, Any]] = None
        sm_client = get_smuebleria_client()

        try:
            sm_data = sm_client.fetch_catalog_and_inventory()
        except Exception as exc:
            errors.append({"source": "smuebleria_inventory", "error": f"{type(exc).__name__}: {str(exc)[:180]}"})

        try:
            sm_prices = sm_client.fetch_price_list()
        except Exception as exc:
            errors.append({"source": "smuebleria_pricelist", "error": f"{type(exc).__name__}: {str(exc)[:180]}"})

        has_paso2_sales = (
            conn.execute("SELECT 1 FROM sales_history WHERE source = 'paso2_ventas' LIMIT 1").fetchone() is not None
        )

        if include_sales_history and not has_paso2_sales:
            try:
                sm_sales_res = sm_client.fetch_sales_history(months=sales_months, as_of=today_dt)
            except Exception as exc:
                errors.append({"source": "smuebleria_sales", "error": f"{type(exc).__name__}: {str(exc)[:180]}"})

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
        # 2b. MCP-REPOCITORIO (100% SOLO LECTURA en RAM, 0 copias: solo campos
        #     faltantes del PM Sec. 6/16 + fotos/acabados de respaldo)
        # ------------------------------------------------------------------
        mcp_data: Optional[Dict[str, Any]] = None
        if include_mcp_catalog:
            try:
                mcp_client = get_mcp_repositorio_client()
                mcp_data = mcp_client.fetch_mcp_catalog(force=False)
            except Exception as exc:
                errors.append({"source": "mcp_repositorio", "error": f"{type(exc).__name__}: {str(exc)[:180]}"})

        # ------------------------------------------------------------------
        # 3. Fotos (1: Google Drive Cotizacipón `1OZIssxbDxu001aO_iLeyvWHaHnWlqDmg`,
        #    2: MCP-REPOCITORIO `fotos/` + swatches/acabados en RAM,
        #    3: fallback local únicamente si no hay credenciales Google)
        # ------------------------------------------------------------------
        photo_idx = get_photo_index()
        photo_status: Dict[str, Any] = photo_idx.get_status()
        try:
            if include_drive_photos and photo_idx.is_drive_configured():
                photo_status = photo_idx.sync_drive_index(force=True)
            elif include_local_photos and photo_status.get("local_fallback_available"):
                photo_status = photo_idx.sync_local_index(force=True)
            if include_github_photos or include_mcp_catalog:
                photo_idx.sync_github_and_mcp_index(force=False, mcp_catalog=mcp_data)
                photo_status = photo_idx.get_status()
        except Exception as exc:
            errors.append({"source": "photos", "error": f"{type(exc).__name__}: {str(exc)[:180]}"})

        # ------------------------------------------------------------------
        # 4. Odoo 19 (mantenido desconectado / sandbox por instrucción estricta)
        # ------------------------------------------------------------------
        odoo_client = get_odoo_readonly_client()
        odoo_snapshot = odoo_client.get_status()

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

        existing_active_count = int(
            conn.execute("SELECT COUNT(*) FROM products WHERE archived = 0").fetchone()[0]
        )
        # Protección anti-pérdida: si SMueblería falló temporalmente (p. ej. timeout de red o proxy) y la BD
        # ya contiene un catálogo real poblado, NUNCA archivar/borrar el catálogo ni existencias vigentes;
        # aplicar de forma no destructiva LPPT PROVEDORES (OC abiertas + precios faltantes), MCP-REPOCITORIO y fotos.
        if sm_data is None and existing_active_count > 1000:
            lppt_partial_counts = (
                apply_lppt_to_existing_db(conn, lppt_data)
                if lppt_data is not None
                else {}
            )
            mcp_partial_counts = (
                enrich_existing_products_from_mcp(conn, mcp_data)
                if (include_mcp_catalog and mcp_data is not None)
                else {}
            )
            merged_partial_stats = {**lppt_partial_counts, **mcp_partial_counts}
            final_active_count = int(
                conn.execute("SELECT COUNT(*) FROM products WHERE archived = 0").fetchone()[0]
            )
            finished_at = now_iso()
            summary = {
                "status": "partial",
                "mode": "solo_lectura",
                "started_at": started_at,
                "finished_at": finished_at,
                "elapsed_sec": round(time.monotonic() - t0, 2),
                "triggered_by": triggered_by,
                "active_products_in_db": final_active_count,
                "preserved_existing_smuebleria_snapshot": True,
                "stats": merged_partial_stats,
                "sources": {
                    "smuebleria": {"connected": False},
                    "lppt": {
                        "connected": lppt_data is not None,
                        "principal_rows": ((lppt_data or {}).get("purchase_orders") or {}).get("rows_count", 0),
                        "price_list_skus": (lppt_data or {}).get("price_list_count", 0),
                        "csv_metadata_skus": (lppt_data or {}).get("csv_metadata_count", 0),
                        "elapsed_sec": (lppt_data or {}).get("elapsed_sec", 0),
                    },
                    "mcp_repositorio": {
                        "connected": mcp_data is not None,
                        "readonly": True,
                        "zero_disk_copies": True,
                        "repo": (mcp_data or {}).get("repo", "ikerreyna3942-debug/MCP-REPOCITORIO"),
                        "branch": (mcp_data or {}).get("branch", "main"),
                        "catalog_skus": ((mcp_data or {}).get("stats") or {}).get("total_skus", 0),
                        "matched_active_skus": mcp_partial_counts.get("mcp_matched_skus", 0),
                        "enriched_dimensions": mcp_partial_counts.get("mcp_enriched_dimensions", 0),
                        "enriched_cbm": mcp_partial_counts.get("mcp_enriched_cbm", 0),
                        "enriched_model_name": mcp_partial_counts.get("mcp_enriched_model_name", 0),
                        "enriched_characteristics": mcp_partial_counts.get("mcp_enriched_characteristics", 0),
                        "enriched_modular_sets": mcp_partial_counts.get("mcp_enriched_modular_sets", 0),
                        "enriched_cost": mcp_partial_counts.get("mcp_enriched_cost", 0),
                        "enriched_list_price": mcp_partial_counts.get("mcp_enriched_list_price", 0),
                    },
                    "photos": {
                        "primary_source": photo_status.get("primary_source", "google_drive"),
                        "drive_folder_id": photo_status.get("drive_folder_id", "1OZIssxbDxu001aO_iLeyvWHaHnWlqDmg"),
                        "drive_files": photo_status.get("drive_indexed_files", 0),
                        "drive_skus": photo_status.get("drive_indexed_skus", 0),
                        "drive_finish_files": photo_status.get("drive_finish_files", 0),
                        "github_files": photo_status.get("github_indexed_files", 0),
                        "github_keys": photo_status.get("github_indexed_keys", 0),
                        "github_finish_keys": photo_status.get("github_finish_keys", 0),
                    },
                    "odoo19": {
                        "status": odoo_snapshot.get("status", "sin_credenciales"),
                        "connected": bool(odoo_snapshot.get("connected")),
                    },
                },
                "errors": errors,
            }
            sr_cur = conn.execute(
                "INSERT INTO sync_runs (started_at, finished_at, status, triggered_by, summary_json) VALUES (?, ?, 'partial', ?, ?)",
                (started_at, finished_at, triggered_by, json.dumps(summary, ensure_ascii=False)),
            )
            summary["sync_run_id"] = int(sr_cur.lastrowid)
            conn.commit()
            return summary

        sm_products: Dict[str, Dict[str, Any]] = (sm_data or {}).get("products", {})
        sm_sales_list: List[Dict[str, Any]] = (sm_sales_res or {}).get("sales", [])
        lppt_orders_list: List[Dict[str, Any]] = ((lppt_data or {}).get("purchase_orders") or {}).get("orders", [])
        lppt_pricelist: Dict[str, Dict[str, Any]] = (lppt_data or {}).get("price_list", {})
        lppt_csv: Dict[str, Dict[str, Any]] = (lppt_data or {}).get("csv_metadata", {})

        # Índices rápidos por SKU
        lppt_po_by_sku: Dict[str, Dict[str, Any]] = {}
        lppt_customer_folios: set[str] = set()
        for o in lppt_orders_list:
            s = o["sku"]
            if s not in lppt_po_by_sku:
                lppt_po_by_sku[s] = o
            if o.get("sale_folio"):
                lppt_customer_folios.add(o["sale_folio"].strip().upper())

        sales_sample_by_sku: Dict[str, Dict[str, Any]] = {}
        for srow in sm_sales_list:
            sku_s = srow["sku"]
            if sku_s not in sales_sample_by_sku:
                sales_sample_by_sku[sku_s] = srow

        # Universo de SKUs reales activos:
        # SMueblería (ubicaciones válidas) ∪ OC abiertas en LPPT ∪ SKUs con ventas reales en los últimos 24 meses
        active_skus = sorted(
            set(sm_products.keys()) | set(lppt_po_by_sku.keys()) | set(sales_sample_by_sku.keys())
        )

        # Archivar previamente todos los productos (preservando siempre los referenciados en `paso2_ventas`)
        if has_paso2_sales:
            conn.execute(
                """
                UPDATE products SET archived = 1
                WHERE id NOT IN (
                    SELECT DISTINCT product_id FROM sales_history WHERE source = 'paso2_ventas'
                )
                """
            )
        else:
            conn.execute("UPDATE products SET archived = 1")

        # Limpiar snapshots operativos reemplazables (NUNCA tocar `audit_log`, `users`, `parameters`, `saved_views`)
        conn.execute("DELETE FROM inventory_balances")
        conn.execute("DELETE FROM purchase_order_history")
        conn.execute("DELETE FROM purchase_order_lines")
        conn.execute("DELETE FROM purchase_orders")
        conn.execute("DELETE FROM panel_cache")
        conn.execute("DELETE FROM budget_cache")

        # Si extrajimos ventas reales de SMueblería y NO existe carga oficial `paso2_ventas`,
        # reemplazar `sales_history` (nunca borrar ni sustituir `paso2_ventas`)
        preserved_peak_classes: Dict[Tuple[str, str], Tuple[str, Optional[str], Optional[str], str]] = {}
        if sm_sales_res is not None and not has_paso2_sales:
            for pk in conn.execute(
                """
                SELECT sp.folio, p.sku, sp.classification, sp.classified_by, sp.classified_at, sp.notes
                FROM sales_peaks sp
                LEFT JOIN products p ON p.id = sp.product_id
                WHERE sp.classification <> 'Sin clasificar'
                  AND sp.folio NOT LIKE 'FAC-2026-900%'
                  AND sp.folio NOT LIKE 'MES-ATIPICO-%'
                """
            ).fetchall():
                preserved_peak_classes[(pk["folio"], pk["sku"] or "")] = (
                    pk["classification"],
                    pk["classified_by"],
                    pk["classified_at"],
                    pk["notes"] or "",
                )
            conn.execute("DELETE FROM sales_history")
            conn.execute("DELETE FROM sales_peaks")

        sup_cache: Dict[str, int] = {}
        for r in conn.execute("SELECT id, name, sales_system_name, active FROM suppliers ORDER BY active DESC, id ASC").fetchall():
            sid = int(r["id"])
            for nm in (r["name"], r["sales_system_name"]):
                if nm and str(nm).strip():
                    sup_cache.setdefault(" ".join(str(nm).strip().split()).lower(), sid)
        subcat_cache: Dict[str, int] = {
            r["name"].lower(): int(r["id"])
            for r in conn.execute("SELECT id, name FROM top_subcategories").fetchall()
        }

        now = now_iso()
        sku_to_pid: Dict[str, int] = {}
        sku_to_meta: Dict[str, Dict[str, Any]] = {}

        stats: Dict[str, Any] = {
            "products_synced": 0,
            "products_from_smuebleria_inventory": len(sm_products),
            "products_only_in_lppt_po": 0,
            "products_only_in_sales_24m": 0,
            "products_with_cost": 0,
            "products_without_cost": 0,
            "products_with_list_price": 0,
            "products_without_list_price": 0,
            "products_with_cbm": 0,
            "products_without_cbm": 0,
            "products_with_production_days": 0,
            "products_without_production_days": 0,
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
            "lppt_po_without_promised_date": 0,
            "lppt_po_overdue_lines": 0,
            "lppt_po_overdue_90d_lines": 0,
            "sales_history_rows": 0,
            "sales_history_tienda_rows": 0,
            "sales_history_proyecto_rows": 0,
            "sales_peaks_detected": 0,
            "photos_matched_drive": 0,
            "photos_matched_drive_with_finish": 0,
            "photos_matched_local_cotizacion": 0,
            "photos_matched_github": 0,
            "photos_matched_github_with_finish": 0,
            "photos_matched_finish_total": 0,
            "photos_without_match": 0,
            "mcp_matched_skus": 0,
            "mcp_enriched_dimensions": 0,
            "mcp_enriched_cbm": 0,
            "mcp_enriched_model_name": 0,
            "mcp_enriched_collection_name": 0,
            "mcp_enriched_characteristics": 0,
            "mcp_enriched_modular_sets": 0,
            "mcp_enriched_cost": 0,
            "mcp_enriched_list_price": 0,
        }

        mcp_by_sku: Dict[str, Dict[str, Any]] = (mcp_data or {}).get("by_sku", {})
        mcp_compact_index: Dict[str, str] = (mcp_data or {}).get("compact_index", {})

        # Respetar siempre campos editados manualmente por usuarios reales en `audit_log`
        user_edited_fields: Dict[int, set[str]] = defaultdict(set)
        for erow in conn.execute(
            """
            SELECT DISTINCT product_id, field_name
            FROM audit_log
            WHERE product_id IS NOT NULL
              AND entity_type = 'product'
              AND LOWER(username) NOT IN ('sistema', 'seed_inicial', 'live_sync', 'cloud_startup')
            """
        ).fetchall():
            user_edited_fields[int(erow["product_id"])].add(str(erow["field_name"] or ""))

        existing_prods = {
            r["sku"]: int(r["id"])
            for r in conn.execute("SELECT id, sku FROM products").fetchall()
        }
        mcp_pending_enrichment: Dict[int, Dict[str, Any]] = {}

        balance_batch: List[Tuple[int, int, float, float, str]] = []
        today_snapshot_batch: List[Tuple[str, int, int, float, float, float]] = []

        for sku in active_skus:
            sm = sm_products.get(sku)
            smp = sm_prices.get(sku)
            pl = lppt_pricelist.get(sku)
            cm = lppt_csv.get(sku)
            po_sample = lppt_po_by_sku.get(sku)
            s_sample = sales_sample_by_sku.get(sku)
            sku_up = sku.strip().upper()
            mcp = mcp_by_sku.get(sku_up)
            if mcp is None and mcp_compact_index:
                comp_k = re.sub(r"[^A-Z0-9]", "", sku_up)
                mapped_sk = mcp_compact_index.get(comp_k)
                if mapped_sk:
                    mcp = mcp_by_sku.get(mapped_sk)
            if mcp is not None:
                stats["mcp_matched_skus"] += 1

            if sm is None:
                if po_sample is not None:
                    stats["products_only_in_lppt_po"] += 1
                elif s_sample is not None:
                    stats["products_only_in_sales_24m"] += 1

            # Nombre real (sin inventar)
            name = (
                (sm["name"] if sm and sm.get("name") else "")
                or (smp["name"] if smp and smp.get("name") else "")
                or (pl["name"] if pl and pl.get("name") else "")
                or (cm["name"] if cm and cm.get("name") else "")
                or (po_sample["product_name"] if po_sample and po_sample.get("product_name") else "")
                or (s_sample["product_name"] if s_sample and s_sample.get("product_name") else "")
                or sku
            )

            # Categoría y subcategoría canónicas
            raw_rama = (
                (sm["raw_rama"] if sm else "")
                or (smp["raw_rama"] if smp else "")
                or (cm["raw_rama"] if cm else "")
                or (s_sample["raw_rama"] if s_sample else "")
            )
            catalog_subcat = (
                (sm["catalog_subcategory"] if sm and sm.get("catalog_subcategory") else "")
                or (smp["catalog_subcategory"] if smp and smp.get("catalog_subcategory") else "")
                or (pl["catalog_subcategory"] if pl and pl.get("catalog_subcategory") else "")
                or (cm["catalog_subcategory"] if cm and cm.get("catalog_subcategory") else "")
                or (s_sample["catalog_subcategory"] if s_sample and s_sample.get("catalog_subcategory") else "")
            )
            category = sm["category"] if sm else canonicalize_category(raw_rama, catalog_subcat)
            top_subcat_name = _infer_top_subcategory(category, catalog_subcat)
            top_subcat_id = _ensure_top_subcategory(conn, top_subcat_name, category, now, subcat_cache)

            # Modelo, estatus y formatos (solo desde siglas reales SMueblería; sin inventar formatos)
            if sm:
                model_name = sm["model_name"]
                status = sm["parsed_status"]
                formats = sm["parsed_formats"]
                is_top_manual = sm["parsed_is_top_manual"]
            else:
                raw_mod_fallback = (
                    (smp["raw_model"] if smp and smp.get("raw_model") else "")
                    or (s_sample["raw_model"] if s_sample and s_sample.get("raw_model") else "")
                    or (pl["model_name"] if pl and pl.get("model_name") else "")
                    or (cm["model_name"] if cm and cm.get("model_name") else "")
                )
                parsed_fb = parse_modelo_siglas(raw_mod_fallback, fallback_name=name)
                model_name = parsed_fb["clean_model"]
                status = parsed_fb["status"]
                formats = parsed_fb["formats"]
                is_top_manual = parsed_fb["is_top_manual"]

            # Enriquecimiento de `model_name` solo si faltó en SMueblería/LPPT
            if not model_name and mcp and mcp.get("model_name"):
                model_name = str(mcp["model_name"])
                stats["mcp_enriched_model_name"] += 1

            # Proveedor
            sup_raw = (
                (sm["supplier_name"] if sm and sm.get("supplier_name") else "")
                or (smp["supplier_name"] if smp and smp.get("supplier_name") else "")
                or (po_sample["supplier_name"] if po_sample and po_sample.get("supplier_name") else "")
                or (pl["supplier_name"] if pl and pl.get("supplier_name") else "")
                or (cm["supplier_name"] if cm and cm.get("supplier_name") else "")
                or (s_sample["supplier_name"] if s_sample and s_sample.get("supplier_name") else "")
                or "Sin proveedor"
            )
            supplier_id = _resolve_supplier_id_paso2_safe(conn, sup_raw, now, sup_cache)

            # Costo SIN IVA (÷ 1.16 per PM Sec. 16 p. 24); si no existe en SMueblería/LPPT -> respaldo MCP si tiene `cost` explícito
            raw_cost_iva = 0.0
            if sm and sm.get("cost") and sm["cost"] > 0:
                raw_cost_iva = float(sm["cost"])
            elif smp and smp.get("cost_with_iva") and smp["cost_with_iva"] > 0:
                raw_cost_iva = float(smp["cost_with_iva"])
            elif pl and pl.get("cost") and pl["cost"] > 0:
                raw_cost_iva = float(pl["cost"])
            elif cm and cm.get("cost") and cm["cost"] > 0:
                raw_cost_iva = float(cm["cost"])
            elif mcp and mcp.get("cost_with_iva") and float(mcp["cost_with_iva"]) > 0:
                raw_cost_iva = float(mcp["cost_with_iva"])
                stats["mcp_enriched_cost"] += 1
            cost_val = round(raw_cost_iva / iva_divisor, 2) if raw_cost_iva > 0 else 0.0

            # Precio de lista SIN IVA (SMueblería > LPPT > respaldo MCP solo si faltó); si falta -> 0.0
            raw_price_iva = 0.0
            if smp and smp.get("list_price_with_iva") and smp["list_price_with_iva"] > 0:
                raw_price_iva = float(smp["list_price_with_iva"])
            elif pl and pl.get("list_price") and pl["list_price"] > 0:
                raw_price_iva = float(pl["list_price"])
            elif cm and cm.get("list_price") and cm["list_price"] > 0:
                raw_price_iva = float(cm["list_price"])
            elif mcp and mcp.get("list_price_with_iva") and float(mcp["list_price_with_iva"]) > 0:
                raw_price_iva = float(mcp["list_price_with_iva"])
                stats["mcp_enriched_list_price"] += 1
            list_price = round(raw_price_iva / iva_divisor, 2) if raw_price_iva > 0 else 0.0

            # Descuento vigente real de SMueblería (si no viene -> 0.0, sin inventar 20%)
            curr_disc = 0.0
            if smp and smp.get("discount_pct") and smp["discount_pct"] > 0:
                curr_disc = round(float(smp["discount_pct"]), 2)

            # CBM y días de producción reales (si no existen en LPPT -> respaldo CBM de MCP; nunca inventar días de producción)
            cbm_val = cm.get("cbm") if cm else None
            if cbm_val is None and po_sample and po_sample.get("cbm_total") and po_sample.get("qty_ordered"):
                unit_cbm = po_sample["cbm_total"] / po_sample["qty_ordered"]
                if 0.001 <= unit_cbm <= 30.0:
                    cbm_val = round(unit_cbm, 4)
            if cbm_val is None and mcp and mcp.get("cbm") is not None:
                cbm_val = float(mcp["cbm"])
                stats["mcp_enriched_cbm"] += 1

            prod_days = cm.get("production_days") if cm else None
            dimensions = (
                (sm["dimensions"] if sm and sm.get("dimensions") else "")
                or (cm["dimensions"] if cm and cm.get("dimensions") else "")
                or (s_sample["dimensions"] if s_sample and s_sample.get("dimensions") else "")
            )
            if not dimensions and mcp and mcp.get("dimensions"):
                dimensions = str(mcp["dimensions"])
                stats["mcp_enriched_dimensions"] += 1

            certified = {
                "cost": cost_val > 0,
                "list_price": list_price > 0,
                "cbm": cbm_val is not None,
                "production_days": prod_days is not None,
                "status": status != "Sin definir",
                "min_order_qty": False,
            }
            onboarding_ok = 1 if (cost_val > 0 and list_price > 0 and status != "Sin definir") else 0

            # Conteo de fotos (1: Google Drive Cotizacipón -> 2: MCP-REPOCITORIO -> 3: fallback local sin creds)
            ph = photo_idx.get_photos_for_product(sku, product_name=name, auto_sync=False)
            if ph["has_finish_photo"]:
                stats["photos_matched_finish_total"] += 1
            if ph["source"] == "google_drive":
                stats["photos_matched_drive"] += 1
                if ph["has_finish_photo"]:
                    stats["photos_matched_drive_with_finish"] += 1
            elif ph["source"] == "local_cotizacion":
                stats["photos_matched_local_cotizacion"] += 1
            elif ph["source"] == "github":
                stats["photos_matched_github"] += 1
                if ph["has_finish_photo"]:
                    stats["photos_matched_github_with_finish"] += 1
            else:
                stats["photos_without_match"] += 1

            stats["products_with_cost" if cost_val > 0 else "products_without_cost"] += 1
            stats["products_with_list_price" if list_price > 0 else "products_without_list_price"] += 1
            stats["products_with_cbm" if cbm_val is not None else "products_without_cbm"] += 1
            stats["products_with_production_days" if prod_days is not None else "products_without_production_days"] += 1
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
                        current_discount_pct = ?, onboarding_approved = ?,
                        certified_fields_json = ?, odoo_synced_at = ?, archived = 0
                    WHERE id = ?
                    """,
                    (
                        name, dimensions, category, catalog_subcat,
                        top_subcat_id, model_name, supplier_id,
                        cost_val, list_price, cbm_val, prod_days,
                        status, json.dumps(formats, ensure_ascii=False), is_top_manual,
                        curr_disc, onboarding_ok,
                        json.dumps(certified, ensure_ascii=False), now, pid,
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
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1, ?, ?, '["Todas"]', ?, '[]', ?, ?, ?, ?, ?, 0)
                    """,
                    (
                        sku, name, dimensions, category, catalog_subcat,
                        top_subcat_id, model_name, supplier_id,
                        cost_val, list_price, cbm_val, prod_days,
                        status, json.dumps(formats, ensure_ascii=False), is_top_manual,
                        now, curr_disc, onboarding_ok,
                        json.dumps(certified, ensure_ascii=False), now,
                    ),
                )
                pid = int(cur.lastrowid)
                existing_prods[sku] = pid

            sku_to_pid[sku] = pid
            if mcp is not None:
                mcp_pending_enrichment[pid] = mcp
            sku_to_meta[sku] = {
                "id": pid,
                "cost": cost_val,
                "list_price": list_price,
                "model_name": model_name,
                "category": category,
                "catalog_subcategory": catalog_subcat,
                "status": status,
                "current_discount_pct": curr_disc,
            }
            stats["products_synced"] += 1

            # Saldos reales de SMueblería por ubicación + foto diaria REAL únicamente del día de hoy
            if sm:
                for loc_code, (phys, resv) in sm["balances"].items():
                    loc_id = loc_ids.get(loc_code)
                    if not loc_id:
                        continue
                    r_phys = round(phys, 2)
                    r_resv = round(resv, 2)
                    balance_batch.append((pid, loc_id, r_phys, r_resv, now))
                    today_snapshot_batch.append((today, pid, loc_id, r_phys, r_resv, curr_disc))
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

        # Guardar foto diaria real observada hoy (sin fabricar días pasados!)
        conn.executemany(
            """
            INSERT OR REPLACE INTO daily_snapshots (
                snapshot_date, product_id, location_id, qty_physical, qty_reserved, discount_pct
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            today_snapshot_batch,
        )

        # ------------------------------------------------------------------
        # 5. Cargar órdenes de compra abiertas reales desde LPPT `Principal` (sin inventar fechas!)
        # ------------------------------------------------------------------
        po_groups: Dict[str, List[Dict[str, Any]]] = {}
        for o in lppt_orders_list:
            po_groups.setdefault(o["po_number"], []).append(o)

        for po_num, lines in po_groups.items():
            first = lines[0]
            sup_id = _resolve_supplier_id_paso2_safe(conn, first["supplier_name"], now, sup_cache)
            order_date = first.get("order_date") or ""
            promised = first.get("promised_date") or ""  # Sin inventar fecha compromiso si falta en LPPT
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
                (po_id, promised or None, f"Extraída en solo lectura de LPPT PROVEDORES ({first['status']})", now),
            )

            days_overdue = 0
            if promised:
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
                if l.get("amount") and qty_ord > 0:
                    unit_cost = round((float(l["amount"]) / qty_ord) / iva_divisor, 2)
                else:
                    unit_cost = float(sku_to_meta.get(l["sku"], {}).get("cost") or 0.0)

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
                if not promised:
                    stats["lppt_po_without_promised_date"] += 1
                if days_overdue > 0:
                    stats["lppt_po_overdue_lines"] += 1
                if days_overdue > 90:
                    stats["lppt_po_overdue_90d_lines"] += 1

        # ------------------------------------------------------------------
        # 6. Cargar histórico real de ventas 24m desde SMueblería (÷ 1.16 sin IVA)
        #    + detección determinista de picos reales en `sales_peaks`
        # ------------------------------------------------------------------
        if sm_sales_res is not None and sm_sales_list:
            folio_amount_limit = float(get_param(params_map, "peak_folio_amount_mxn", default=1000000.0))
            units_general_limit = int(get_param(params_map, "peak_folio_units_general", default=10))
            units_chairs_limit = int(get_param(params_map, "peak_folio_units_chairs", default=20))

            # Pre-agregar totales por folio y (folio, modelo) para detectar picos reales (PM Sec. 15)
            def _peak_model_key(sku_code: str) -> str:
                raw_m = (sku_to_meta.get(sku_code, {}).get("model_name") or "").strip().lower()
                if raw_m in GENERIC_PEAK_MODEL_NAMES:
                    return sku_code.strip().lower()
                return raw_m

            folio_totals_sin_iva: Dict[str, float] = defaultdict(float)
            folio_model_units: Dict[Tuple[str, str], float] = defaultdict(float)
            for sr in sm_sales_list:
                if sr["channel"] != "Tienda" or sr["units"] <= 0:
                    continue
                f_code = sr["folio"]
                folio_totals_sin_iva[f_code] += max(0.0, sr["line_sales_with_iva"] / iva_divisor)
                folio_model_units[(f_code, _peak_model_key(sr["sku"]))] += sr["units"]

            peak_id_cache: Dict[Tuple[str, str], int] = {}
            sales_batch: List[Tuple[Any, ...]] = []

            for sr in sm_sales_list:
                sku = sr["sku"]
                meta = sku_to_meta.get(sku)
                if not meta:
                    continue
                pid = meta["id"]
                store_id = store_by_code.get(sr["store_code"], store_by_code.get("PC", 1))
                units = float(sr["units"])
                abs_u = abs(units) or 1.0
                net_total_sin_iva = float(sr["line_sales_with_iva"]) / iva_divisor
                cost_total_sin_iva = float(sr["line_cost_with_iva"]) / iva_divisor
                net_unit = round(net_total_sin_iva / abs_u, 2)
                cost_unit = round(cost_total_sin_iva / abs_u, 2) if cost_total_sin_iva > 0 else float(meta["cost"] or 0.0)
                list_unit = float(meta["list_price"] or 0.0)

                # Descuento estimado comparando precio neto vs precio de lista vigente (PM Sec. 16 p. 29)
                disc_pct = 0.0
                disc_est = 0
                if list_unit > 0 and net_unit > 0 and net_unit < list_unit:
                    disc_pct = round(max(0.0, min(95.0, (1.0 - net_unit / list_unit) * 100.0)), 2)
                    disc_est = 1

                folio = sr["folio"]
                is_special = (
                    1
                    if (
                        meta["status"] == "Bajo pedido"
                        or folio.upper() in lppt_customer_folios
                        or "ESPECIAL" in (sr.get("raw_rama") or "").upper()
                        or "ESPECIAL" in (sr.get("catalog_subcategory") or "").upper()
                    )
                    else 0
                )
                is_return = 1 if units < 0 else 0

                # Verificar si la partida cumple regla de pico real
                peak_id: Optional[int] = None
                if sr["channel"] == "Tienda" and not is_return:
                    m_name_raw = meta["model_name"] or sku
                    m_key = _peak_model_key(sku)
                    sub_low = f"{meta['category']} {meta['catalog_subcategory']}".lower()
                    is_chair = ("silla" in sub_low) or ("banco" in sub_low)
                    u_limit = units_chairs_limit if is_chair else units_general_limit
                    f_amt = folio_totals_sin_iva.get(folio, 0.0)
                    fm_units = folio_model_units.get((folio, m_key), 0.0)

                    det_type: Optional[str] = None
                    if f_amt >= folio_amount_limit:
                        det_type = "folio_monto"
                    elif fm_units >= u_limit:
                        det_type = "folio_piezas"

                    if det_type:
                        pk_key = (folio, sku)
                        if pk_key not in peak_id_cache:
                            prev_cls = preserved_peak_classes.get(pk_key)
                            cls_val = prev_cls[0] if prev_cls else "Sin clasificar"
                            cls_by = prev_cls[1] if prev_cls else None
                            cls_at = prev_cls[2] if prev_cls else None
                            cls_notes = (
                                prev_cls[3]
                                if prev_cls
                                else f"Detectado automáticamente desde SMueblería ({det_type}, folio {folio})"
                            )
                            pk_cur = conn.execute(
                                """
                                INSERT INTO sales_peaks (
                                    product_id, model_name, folio, period_ym, detection_type,
                                    magnitude_units, magnitude_amount, classification,
                                    classified_by, classified_at, notes, created_at
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    pid,
                                    m_name_raw,
                                    folio,
                                    sr["sale_date"][:7],
                                    det_type,
                                    round(fm_units, 2),
                                    round(f_amt, 2),
                                    cls_val,
                                    cls_by,
                                    cls_at,
                                    cls_notes,
                                    now,
                                ),
                            )
                            peak_id_cache[pk_key] = int(pk_cur.lastrowid)
                            stats["sales_peaks_detected"] += 1
                        peak_id = peak_id_cache[pk_key]

                sales_batch.append(
                    (
                        sr["sale_date"],
                        folio,
                        pid,
                        sku,
                        store_id,
                        units,
                        net_unit,
                        list_unit,
                        disc_pct,
                        disc_est,
                        cost_unit,
                        sr["channel"],
                        is_special,
                        is_return,
                        peak_id,
                        "smuebleria",
                    )
                )
                if sr["channel"] == "Proyecto":
                    stats["sales_history_proyecto_rows"] += 1
                else:
                    stats["sales_history_tienda_rows"] += 1

            conn.executemany(
                """
                INSERT INTO sales_history (
                    sale_date, folio, product_id, sku, store_id, units,
                    net_price_unit, list_price_unit, discount_pct, discount_estimated,
                    unit_cost, channel, is_special_order, is_return, peak_id, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                sales_batch,
            )
            stats["sales_history_rows"] = len(sales_batch)

        # ------------------------------------------------------------------
        # 7. Purgar cualquier dato ficticio heredado de `seed_data.py`
        # ------------------------------------------------------------------
        purged_synthetic = purge_synthetic_demo_data(conn, odoo_connected=False)

        # ------------------------------------------------------------------
        # 6b. Aplicar enriquecimiento de campos faltantes desde `MCP-REPOCITORIO`
        #     (características reales, colección y sets/modulares de `admin-salas.js`)
        #     DESPUÉS de purgar seed y respetando siempre ediciones reales de usuario.
        # ------------------------------------------------------------------
        if mcp_pending_enrichment:
            prod_state_rows = conn.execute(
                """
                SELECT id, collection_name, characteristics_json, set_number
                FROM products
                WHERE archived = 0
                """
            ).fetchall()
            prod_state = {int(r["id"]): dict(r) for r in prod_state_rows}
            new_char_catalog_names: set[str] = set()

            for pid, mcp_rec in mcp_pending_enrichment.items():
                pstate = prod_state.get(pid)
                if not pstate:
                    continue
                edited_f = user_edited_fields.get(pid, set())

                # Colección (solo si falta y no fue editada manualmente)
                mcp_coll = (mcp_rec.get("collection_name") or "").strip()
                if (
                    mcp_coll
                    and not (pstate.get("collection_name") or "").strip()
                    and "collection_name" not in edited_f
                ):
                    conn.execute("UPDATE products SET collection_name = ? WHERE id = ?", (mcp_coll, pid))
                    stats["mcp_enriched_collection_name"] += 1

                # Características reales (Tela, Color, Madera, Acabado — solo si faltan y no fueron editadas por usuario)
                mcp_chars = mcp_rec.get("characteristics") or []
                cur_chars_raw = (pstate.get("characteristics_json") or "[]").strip()
                if (
                    mcp_chars
                    and cur_chars_raw in ("", "[]")
                    and "characteristics_json" not in edited_f
                ):
                    conn.execute(
                        "UPDATE products SET characteristics_json = ? WHERE id = ?",
                        (json.dumps(mcp_chars, ensure_ascii=False), pid),
                    )
                    stats["mcp_enriched_characteristics"] += 1
                    for tag in mcp_chars:
                        new_char_catalog_names.add(str(tag))

                # Sets y salas modulares reales (`admin-salas.js`, solo si falta y no fue editado por usuario)
                mcp_set = mcp_rec.get("set_number")
                if (
                    mcp_set
                    and not (pstate.get("set_number") or "").strip()
                    and "set_number" not in edited_f
                    and "set_role" not in edited_f
                ):
                    set_role = (mcp_rec.get("set_role") or "")[:120]
                    set_qty = max(1, int(mcp_rec.get("set_qty_per_set") or 1))
                    is_mod = 1 if mcp_rec.get("is_modular") else 0
                    mod_cfg_json = (
                        json.dumps(mcp_rec["modular_typical_config"], ensure_ascii=False)
                        if mcp_rec.get("modular_typical_config")
                        else None
                    )
                    conn.execute(
                        """
                        UPDATE products
                        SET set_number = ?, set_role = ?, set_qty_per_set = ?,
                            is_modular = ?, modular_typical_config_json = ?
                        WHERE id = ?
                        """,
                        (mcp_set, set_role, set_qty, is_mod, mod_cfg_json, pid),
                    )
                    conn.execute(
                        """
                        INSERT INTO product_set_memberships (set_number, product_id, role, qty_per_set)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(set_number, product_id) DO UPDATE SET
                            role = excluded.role,
                            qty_per_set = excluded.qty_per_set
                        """,
                        (mcp_set, pid, set_role, set_qty),
                    )
                    stats["mcp_enriched_modular_sets"] += 1

            # Registrar características reales enriquecidas en el catálogo controlado (idempotente)
            if new_char_catalog_names:
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO characteristics_catalog (
                        name, description, active, created_by, created_at
                    ) VALUES (?, 'Enriquecida en solo lectura desde MCP-REPOCITORIO', 1, 'mcp_repositorio', ?)
                    """,
                    [(cname, now) for cname in sorted(new_char_catalog_names)],
                )

        # Enriquecimiento temporal automático desde datos reales de SMueblería (sin inventar ni pisar ediciones manuales)
        bf_stats = backfill_commercial_defaults_from_smuebleria(conn)
        stats["smuebleria_backfill"] = bf_stats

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
            "active_products_in_db": stats["products_synced"],
            "iva_divisor_applied": iva_divisor,
            "stats": stats,
            "purged_synthetic": purged_synthetic,
            "sources": {
                "smuebleria": {
                    "connected": sm_data is not None,
                    "raw_xml_rows": (sm_data or {}).get("raw_xml_rows", 0),
                    "excluded_branch_rows": (sm_data or {}).get("excluded_branch_rows", 0),
                    "distinct_skus": (sm_data or {}).get("distinct_skus", 0),
                    "price_list_skus": len(sm_prices),
                    "sales_history_rows": (sm_sales_res or {}).get("loaded_rows", 0),
                    "sales_date_from": (sm_sales_res or {}).get("date_from"),
                    "sales_date_to": (sm_sales_res or {}).get("date_to"),
                    "sales_elapsed_sec": (sm_sales_res or {}).get("elapsed_sec", 0),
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
                    "primary_source": photo_status.get("primary_source", "google_drive"),
                    "drive_folder_id": photo_status.get("drive_folder_id", "1OZIssxbDxu001aO_iLeyvWHaHnWlqDmg"),
                    "drive_files": photo_status.get("drive_indexed_files", 0),
                    "drive_skus": photo_status.get("drive_indexed_skus", 0),
                    "drive_finish_files": photo_status.get("drive_finish_files", 0),
                    "local_cotizacion_files": photo_status.get("local_indexed_files", 0),
                    "local_cotizacion_skus": photo_status.get("local_indexed_skus", 0),
                    "github_files": photo_status.get("github_indexed_files", 0),
                    "github_keys": photo_status.get("github_indexed_keys", 0),
                    "github_finish_keys": photo_status.get("github_finish_keys", 0),
                    "mcp_product_drive_refs": photo_status.get("mcp_product_drive_refs", 0),
                    "mcp_finish_drive_refs": photo_status.get("mcp_finish_drive_refs", 0),
                },
                "mcp_repositorio": {
                    "connected": mcp_data is not None,
                    "readonly": True,
                    "zero_disk_copies": True,
                    "repo": (mcp_data or {}).get("repo", "ikerreyna3942-debug/MCP-REPOCITORIO"),
                    "branch": (mcp_data or {}).get("branch", "main"),
                    "catalog_skus": ((mcp_data or {}).get("stats") or {}).get("total_skus", 0),
                    "matched_active_skus": stats["mcp_matched_skus"],
                    "enriched_dimensions": stats["mcp_enriched_dimensions"],
                    "enriched_cbm": stats["mcp_enriched_cbm"],
                    "enriched_model_name": stats["mcp_enriched_model_name"],
                    "enriched_characteristics": stats["mcp_enriched_characteristics"],
                    "enriched_modular_sets": stats["mcp_enriched_modular_sets"],
                    "enriched_cost": stats["mcp_enriched_cost"],
                    "enriched_list_price": stats["mcp_enriched_list_price"],
                },
                "odoo19": {
                    "status": odoo_snapshot.get("status", "sin_credenciales"),
                    "connected": bool(odoo_snapshot.get("connected")),
                },
            },
            "errors": errors,
        }

        sr_cur = conn.execute(
            "INSERT INTO sync_runs (started_at, finished_at, status, triggered_by, summary_json) VALUES (?, ?, ?, ?, ?)",
            (started_at, finished_at, summary["status"], triggered_by, json.dumps(summary, ensure_ascii=False)),
        )
        summary["sync_run_id"] = int(sr_cur.lastrowid)
        record_audit(
            conn,
            user={"id": None, "username": triggered_by, "role": "sistema"},
            entity_type="sync",
            field_name="live_extract_readonly",
            old_value="",
            new_value=(
                f"{stats['products_synced']} productos, {stats['lppt_po_lines']} líneas OC, "
                f"{stats['sales_history_rows']} partidas venta 24m"
            ),
            reason="Extracción real 100% solo lectura desde SMueblería (catálogo/precios/ventas 24m), LPPT y fotos",
        )
        conn.commit()
        return summary
    finally:
        conn.close()


def backfill_commercial_defaults_from_smuebleria(conn: sqlite3.Connection) -> Dict[str, Any]:
    """Llena temporalmente `allowed_formats_json`, `status` (sin certificar) y `onboarding_approved`
    a partir de la actividad real ya importada de SMueblería (ventas, inventario u OC abiertas),
    para que el catálogo activo calcule semáforos y sugeridos sin quedar bloqueado en 'Sin datos'.

    Reglas estrictas:
    - 100% local sobre SQLite (cero escrituras externas).
    - Nunca sobrescribe ediciones manuales registradas en `audit_log` ni productos `Candidato`/`Baja`/`Outlet`/`Rezagado`.
    - Mantiene `certified_fields_json["status"] = False` para que Comercial sepa qué estatus fue asignado temporalmente.
    """
    active_formats = [
        str(r["format"]).strip()
        for r in conn.execute("SELECT DISTINCT format FROM stores WHERE active = 1 ORDER BY format").fetchall()
        if str(r["format"] or "").strip()
    ] or ["Creata", "Living", "Casa"]

    formats_by_prod: Dict[int, set] = {}
    active_prod_ids: set = set()

    for r in conn.execute(
        """
        SELECT ib.product_id, l.location_type, s.format
        FROM inventory_balances ib
        JOIN locations l ON l.id = ib.location_id
        LEFT JOIN stores s ON s.id = l.store_id
        WHERE ib.qty_physical > 0 OR ib.qty_reserved > 0
        """
    ).fetchall():
        pid = int(r["product_id"])
        active_prod_ids.add(pid)
        if r["format"]:
            formats_by_prod.setdefault(pid, set()).add(str(r["format"]).strip())

    for r in conn.execute(
        """
        SELECT DISTINCT sh.product_id, s.format
        FROM sales_history sh
        LEFT JOIN stores s ON s.id = sh.store_id
        WHERE sh.is_return = 0 AND sh.units > 0
        """
    ).fetchall():
        pid = int(r["product_id"])
        active_prod_ids.add(pid)
        if r["format"]:
            formats_by_prod.setdefault(pid, set()).add(str(r["format"]).strip())

    for r in conn.execute(
        """
        SELECT DISTINCT pol.product_id
        FROM purchase_order_lines pol
        JOIN purchase_orders po ON po.id = pol.po_id
        WHERE po.status IN ('draft', 'open', 'partial') AND pol.line_status IN ('open', 'partial')
        """
    ).fetchall():
        active_prod_ids.add(int(r["product_id"]))

    manual_edited: Dict[int, set] = {}
    for r in conn.execute(
        """
        SELECT DISTINCT product_id, field_name
        FROM audit_log
        WHERE product_id IS NOT NULL
          AND field_name IN ('status', 'allowed_formats_json', 'format', 'onboarding_approved')
          AND LOWER(COALESCE(username, '')) NOT IN ('sistema', 'sync_cli', 'cloud_startup')
        """
    ).fetchall():
        manual_edited.setdefault(int(r["product_id"]), set()).add(str(r["field_name"]))

    rows = conn.execute(
        """
        SELECT id, category, cost, status, allowed_formats_json,
               onboarding_approved, certified_fields_json
        FROM products
        WHERE archived = 0
        """
    ).fetchall()

    counts = {
        "evaluated_active_products": len(rows),
        "products_with_smuebleria_activity": len(active_prod_ids),
        "updated_status_temporal": 0,
        "updated_allowed_formats": 0,
        "updated_onboarding_approved": 0,
        "total_products_updated": 0,
    }

    for r in rows:
        pid = int(r["id"])
        if pid not in active_prod_ids:
            continue
        cost_val = float(r["cost"] or 0.0)
        cat = str(r["category"] or "").strip()
        if cost_val <= 0 or not cat:
            continue

        edited = manual_edited.get(pid, set())
        cur_status = str(r["status"] or "").strip()
        try:
            cur_formats = json.loads(r["allowed_formats_json"] or "[]")
            if not isinstance(cur_formats, list):
                cur_formats = []
        except Exception:
            cur_formats = []
        cur_onb = int(r["onboarding_approved"] or 0)
        try:
            cert_map = json.loads(r["certified_fields_json"] or "{}")
            if not isinstance(cert_map, dict):
                cert_map = {}
        except Exception:
            cert_map = {}

        new_status = cur_status
        new_formats = list(cur_formats)
        new_onb = cur_onb
        changed = False

        if cur_status in ("", "Sin definir") and "status" not in edited:
            new_status = "Maestra"
            cert_map["status"] = False
            counts["updated_status_temporal"] += 1
            changed = True

        if not new_formats and "allowed_formats_json" not in edited and "format" not in edited:
            inferred = sorted(formats_by_prod.get(pid) or active_formats)
            new_formats = inferred
            counts["updated_allowed_formats"] += 1
            changed = True

        if (
            cur_onb == 0
            and "onboarding_approved" not in edited
            and new_status not in ("", "Sin definir", "Candidato")
            and bool(new_formats)
        ):
            new_onb = 1
            counts["updated_onboarding_approved"] += 1
            changed = True

        if changed:
            conn.execute(
                """
                UPDATE products
                SET status = ?, allowed_formats_json = ?, onboarding_approved = ?, certified_fields_json = ?
                WHERE id = ?
                """,
                (
                    new_status,
                    json.dumps(new_formats, ensure_ascii=False),
                    new_onb,
                    json.dumps(cert_map, ensure_ascii=False),
                    pid,
                ),
            )
            counts["total_products_updated"] += 1

    return counts


def get_connections_status(conn: Optional[sqlite3.Connection] = None) -> Dict[str, Any]:
    """Devuelve el estado de todas las conexiones de solo lectura y del modo sandbox local."""
    sm = get_smuebleria_client()
    lppt = get_lppt_client()
    odoo_ro = get_odoo_readonly_client()
    photos = get_photo_index().get_status()
    sandbox = get_odoo_adapter().get_status(conn)

    last_run: Optional[Dict[str, Any]] = None
    merged_sources: Dict[str, Any] = {}
    active_products_count = 0
    if conn is not None:
        try:
            recent_runs = conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 12").fetchall()
            if recent_runs:
                row = recent_runs[0]
                last_summary = json.loads(row["summary_json"] or "{}")
                last_run = {
                    "id": row["id"],
                    "started_at": row["started_at"],
                    "finished_at": row["finished_at"],
                    "status": row["status"],
                    "triggered_by": row["triggered_by"],
                    "summary": last_summary,
                }
                for rr in recent_runs:
                    rs = json.loads(rr["summary_json"] or "{}")
                    r_srcs = rs.get("sources") or {}
                    for skey, sval in r_srcs.items():
                        if not isinstance(sval, dict):
                            continue
                        if skey not in merged_sources:
                            merged_sources[skey] = dict(sval)
                        else:
                            for fk, fv in sval.items():
                                if merged_sources[skey].get(fk) in (None, 0, "", False) and fv not in (None, 0, "", False):
                                    merged_sources[skey][fk] = fv
                    r_stats = rs.get("stats") or {}
                    cur_stats = last_summary.setdefault("stats", {})
                    for k_stat in ("lppt_po_lines", "lppt_po_overdue_90d_lines", "lppt_po_headers"):
                        if cur_stats.get(k_stat) in (None, 0) and r_stats.get(k_stat):
                            cur_stats[k_stat] = r_stats[k_stat]
            active_products_count = int(
                conn.execute("SELECT COUNT(*) FROM products WHERE archived = 0").fetchone()[0]
            )
        except sqlite3.OperationalError:
            pass

    last_sources = merged_sources if merged_sources else ((last_run.get("summary") or {}).get("sources", {}) if last_run else {})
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
                "price_list_skus": sm_last.get("price_list_skus", 0),
                "sales_history_rows": sm_last.get("sales_history_rows", 0),
                "operations": [
                    "ObtenerProductosInventariosSucursalesTodos",
                    "ObtenerReporteListaPrecios",
                    "ObtenerReporteProductosVentas",
                ],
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
            "drive_photos": {
                "name": "Google Drive Cotizacipón (fuente principal RAM)",
                "mode": "solo_lectura",
                "primary": True,
                "folder_id": drive_info.get("folder_id")
                or (last_sources.get("photos") or {}).get("drive_folder_id")
                or "1OZIssxbDxu001aO_iLeyvWHaHnWlqDmg",
                "scope": drive_info.get("scope", "https://www.googleapis.com/auth/drive.readonly"),
                "configured": bool(drive_info.get("configured")),
                "indexed_files": int(drive_info.get("indexed_files") or (last_sources.get("photos") or {}).get("drive_files") or 0),
                "indexed_skus": int(drive_info.get("indexed_skus") or (last_sources.get("photos") or {}).get("drive_skus") or 0),
                "finish_files": int(drive_info.get("finish_files") or (last_sources.get("photos") or {}).get("drive_finish_files") or 0),
                "last_scan_at": drive_info.get("last_scan_at") or last_finished,
                "status": (
                    "conectado"
                    if int(drive_info.get("indexed_files") or (last_sources.get("photos") or {}).get("drive_files") or 0) > 0
                    else drive_info.get("status", "sin_credenciales")
                ),
                "writes_blocked": True,
            },
            "cotizacion_photos": {
                "name": "Carpeta local Cotizacipón (fallback RAM sin credenciales Google)",
                "mode": "solo_lectura",
                "available": photos["local_fallback_available"],
                "indexed_files": photos["local_indexed_files"],
                "indexed_skus": photos["local_indexed_skus"],
                "last_scan_at": photos["local_last_scan_at"],
                "status": "conectado" if photos["local_indexed_files"] > 0 else ("fallback" if photos["local_fallback_available"] else "no_disponible"),
                "writes_blocked": True,
            },
            "github_photos": {
                "name": "GitHub MCP-REPOCITORIO (fotos y acabados de respaldo en RAM, 0 copias)",
                "mode": "solo_lectura_ram",
                "repo": photos["repo"],
                "indexed_files": photos.get("github_indexed_files", 0),
                "indexed_keys": photos.get("github_indexed_keys", 0),
                "keys_with_finish": photos.get("github_finish_keys", 0),
                "mcp_product_drive_refs": photos.get("mcp_product_drive_refs", 0),
                "mcp_finish_drive_refs": photos.get("mcp_finish_drive_refs", 0),
                "last_sync_at": photos.get("github_last_sync_at"),
                "status": "conectado" if (photos.get("github_indexed_files", 0) > 0 or photos.get("mcp_finish_drive_refs", 0) > 0) else "listo",
                "writes_blocked": True,
            },
            "mcp_repositorio": {
                **get_mcp_repositorio_client().get_mcp_status(),
                "last_extract": last_sources.get("mcp_repositorio") or {},
            },
            "odoo19": odoo_ro.get_status(),
        },
    }
