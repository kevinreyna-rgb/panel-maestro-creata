"""Motor de Exhibición, Pruebas, Semáforo (9 indicadores) y Alertas (PM Sec. 8, 9.6, 9.7, 16).

Implementa:
- Tiendas permitidas calculadas por (formato, ciudad) + excepciones vigentes.
- Estado en cada tienda (`En piso`, `Falta`, `Sin espacio`, `En camino`, `No aplica`).
- Ocupación del piso vs capacidad por tienda y categoría (`store_capacities`).
- Sugeridos semanales `Sale` y `Entra` por tienda y Top faltantes.
- Evaluación de Prueba (60 días, >= 90% promedio subcategoría Top + propuesta salida Maestra).
- Comparativa Nuevo contra viejo a la misma edad de exhibición (`mejor`/`igual`/`peor`).
- Los 9 indicadores del Semáforo (`verde`, `ámbar`, `rojo`, `gris` con palabra, ícono y acción en rojo).
- Todas las alertas de PM Sec. 9.7 + Sec. 16 + D2 (`Orden vencida más de 90 días`).
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from db import rows_to_dicts
from engines import (
    NO_EXHIBITION_CATEGORIES,
    ParamResolver,
    compute_product_costs,
    get_as_of_date,
    is_store_warehouse_reliable,
    json_list,
    parse_date,
)
from engines.category_engine import resolve_product_category

SEMAPHORE_ICONS = {
    "verde": "check_circle",
    "ámbar": "warning",
    "rojo": "error",
    "gris": "help_outline",
}

SEMAPHORE_SEVERITY = {
    "rojo": 3,
    "ámbar": 2,
    "gris": 1,
    "verde": 0,
}

NO_EXHIBITION_STATUSES = {"Bajo pedido", "Baja", "Outlet", "Candidato", "Sin definir"}
NO_UNEXHIBITED_COUNTER_STATUSES = {"Bajo pedido", "Baja", "Sustituto"}
DEFAULT_BRIEF_EXIT_GRACE_DAYS = 7


def compute_floor_tenure_intervals(
    events: List[Dict[str, Any]],
    as_of: date,
    *,
    on_floor_today: bool = False,
    brief_exit_grace_days: int = DEFAULT_BRIEF_EXIT_GRACE_DAYS,
) -> Dict[str, Any]:
    """Precalcula antigüedad en exhibición desde eventos ordenados (`entrada_piso`, `salida_piso`).

    Manejo de reingresos sin inflar antigüedad:
    - Suma únicamente los días realmente exhibidos (`accumulated_floor_days`), excluyendo días fuera de piso.
    - Salidas breves (`<= brief_exit_grace_days`) no reinician `current_streak_start_date` (reacomodos/limpieza).
    - Salidas mayores a `brief_exit_grace_days` reinician `current_streak_start_date` al reingreso e incrementan `reentry_count`.
    - Conserva `first_exhibition_date` como la primera entrada histórica a piso.
    """
    ordered = sorted(
        (ev for ev in events if ev.get("event_date") and ev.get("event_type") in ("entrada_piso", "salida_piso")),
        key=lambda ev: (str(ev["event_date"]), 0 if ev["event_type"] == "entrada_piso" else 1),
    )

    first_entry: Optional[date] = None
    streak_start: Optional[date] = None
    open_entry: Optional[date] = None
    last_exit: Optional[date] = None
    accumulated_days = 0
    reentry_count = 0

    for ev in ordered:
        dt = parse_date(ev.get("event_date"))
        if dt is None or dt > as_of:
            continue
        etype = ev["event_type"]
        if etype == "entrada_piso":
            if first_entry is None:
                first_entry = dt
            if open_entry is None:
                if last_exit is not None and (dt - last_exit).days > brief_exit_grace_days:
                    streak_start = dt
                    reentry_count += 1
                elif streak_start is None:
                    streak_start = dt
                open_entry = dt
        elif etype == "salida_piso":
            if open_entry is not None:
                if dt >= open_entry:
                    accumulated_days += (dt - open_entry).days
                open_entry = None
            last_exit = dt

    if open_entry is not None:
        if on_floor_today or last_exit is None or open_entry > last_exit:
            accumulated_days += max(0, (as_of - open_entry).days)
    elif on_floor_today and streak_start is None:
        streak_start = as_of
        if first_entry is None:
            first_entry = as_of

    return {
        "first_exhibition_date": first_entry.isoformat() if first_entry else None,
        "current_streak_start_date": streak_start.isoformat() if streak_start else None,
        "accumulated_floor_days": int(accumulated_days),
        "last_exit_date": last_exit.isoformat() if last_exit else None,
        "reentry_count": int(reentry_count),
    }


def compute_allowed_stores(
    product: Dict[str, Any],
    stores: List[Dict[str, Any]],
    exceptions: List[Dict[str, Any]],
    as_of: date,
) -> Dict[int, Dict[str, Any]]:
    """Calcula las tiendas permitidas y obligación de exhibición por categoría DOC 4 + (formato, ciudad) + excepciones."""
    formats = set(json_list(product.get("allowed_formats_json")))
    cities = set(json_list(product.get("allowed_cities_json")))
    status = product.get("status", "")
    ccat = resolve_product_category(product)
    is_unapproved_legacy = (
        status in ("Candidato", "Sin definir")
        and not product.get("onboarding_approved")
        and not product.get("creata_category")
    )
    no_exhibition = (
        ccat in NO_EXHIBITION_CATEGORIES
        or (status in ("Outlet", "Bajo pedido") and ccat not in ("TOP", "EXMAE"))
        or is_unapproved_legacy
    )

    exc_by_store: Dict[int, Dict[str, Any]] = {}
    for ex in exceptions:
        if ex["product_id"] != product["id"] or not ex.get("active"):
            continue
        exp_dt = parse_date(ex.get("expires_at"))
        if exp_dt and exp_dt < as_of:
            continue
        exc_by_store[ex["store_id"]] = ex

    result: Dict[int, Dict[str, Any]] = {}
    for st in stores:
        sid = st["id"]
        matches_fmt = st["format"] in formats
        matches_city = ("Todas" in cities) or (st["city"] in cities)
        allowed = matches_fmt and matches_city
        ex = exc_by_store.get(sid)
        exception_note = None
        if ex:
            if ex["exception_type"] == "include":
                allowed = True
                exception_note = f"Incluida por excepción: {ex['reason']}"
            elif ex["exception_type"] == "exclude":
                allowed = False
                exception_note = f"Excluida por excepción: {ex['reason']}"

        eff_allowed = bool(allowed and not no_exhibition)
        if not eff_allowed:
            obligation = "no_aplica"
        elif ccat in ("TOP", "EXMAE"):
            obligation = "obligatoria"
        elif ccat == "NEW":
            obligation = "prueba"
        elif ccat in ("LINE", "DESCON"):
            obligation = "permitida"
        else:
            obligation = "no_aplica"

        result[sid] = {
            "store_id": sid,
            "store_code": st["code"],
            "store_name": st["name"],
            "format": st["format"],
            "city": st["city"],
            "allowed": eff_allowed,
            "obligation": obligation,
            "exception_note": exception_note,
        }
    return result


def compute_exhibition_state(
    conn: sqlite3.Connection,
    params: ParamResolver,
    sales_result: Dict[str, Any],
    as_of: Optional[date] = None,
    *,
    shared_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Calcula tiendas permitidas, ocupación vs capacidad, estado por tienda, sugeridos Sale/Entra,
    evaluación de Prueba y comparativa Nuevo contra viejo."""
    as_of = as_of or get_as_of_date(conn)
    days_per_month = float(params("days_per_month"))
    sd = shared_data or {}

    stores = sd.get("stores") if "stores" in sd else rows_to_dicts(conn.execute("SELECT * FROM stores WHERE active = 1 ORDER BY id").fetchall())
    stores_by_id = {s["id"]: s for s in stores}
    locations = sd.get("locations") if "locations" in sd else rows_to_dicts(conn.execute("SELECT * FROM locations WHERE active = 1").fetchall())
    products = sd.get("products") if "products" in sd else rows_to_dicts(conn.execute("SELECT * FROM products WHERE archived = 0").fetchall())
    products_by_id = sd.get("products_by_id") if "products_by_id" in sd else {p["id"]: p for p in products}
    exceptions = sd.get("exceptions") if "exceptions" in sd else rows_to_dicts(conn.execute("SELECT * FROM product_store_exceptions WHERE active = 1").fetchall())
    cap_rows = sd.get("cap_rows") if "cap_rows" in sd else rows_to_dicts(conn.execute("SELECT * FROM store_capacities").fetchall())
    inv_rows = sd.get("inv_rows") if "inv_rows" in sd else rows_to_dicts(conn.execute("SELECT * FROM inventory_balances").fetchall())
    reservations = (
        sd["reservations"]
        if "reservations" in sd
        else rows_to_dicts(conn.execute("SELECT * FROM exhibition_reservations WHERE status = 'apartado'").fetchall())
    )
    suppliers = (
        sd["suppliers"]
        if "suppliers" in sd
        else {s["id"]: s for s in rows_to_dicts(conn.execute("SELECT * FROM suppliers").fetchall())}
    )
    set_memberships = (
        sd["set_memberships"]
        if "set_memberships" in sd
        else rows_to_dicts(conn.execute("SELECT * FROM product_set_memberships").fetchall())
    )
    try:
        floor_events = (
            sd["floor_display_events"]
            if "floor_display_events" in sd
            else rows_to_dicts(
                conn.execute(
                    "SELECT product_id, store_id, event_type, event_date, qty_after "
                    "FROM floor_display_events ORDER BY event_date DESC, id DESC"
                ).fetchall()
            )
        )
    except sqlite3.OperationalError:
        floor_events = []

    # Órdenes abiertas destinadas a exhibición por tienda (respetando D2)
    exclude_90_enabled = bool(params("exclude_po_overdue_enabled"))
    exclude_90_days = int(params("exclude_po_overdue_days"))
    po_exh_rows = rows_to_dicts(
        conn.execute(
            """
            SELECT pol.product_id, pol.target_store_id, pol.qty_ordered, pol.qty_received,
                   po.current_promised_date, po.status
            FROM purchase_order_lines pol
            JOIN purchase_orders po ON po.id = pol.po_id
            WHERE po.status IN ('draft', 'open', 'partial')
              AND pol.line_status IN ('open', 'partial')
              AND pol.for_exhibition = 1
              AND pol.target_store_id IS NOT NULL
            """
        ).fetchall()
    )
    en_camino_exh: Dict[Tuple[int, int], float] = defaultdict(float)
    for pr in po_exh_rows:
        rem = max(0.0, float(pr["qty_ordered"] or 0.0) - float(pr["qty_received"] or 0.0))
        if rem <= 0:
            continue
        prom = parse_date(pr["current_promised_date"])
        days_over = (as_of - prom).days if prom else 0
        if exclude_90_enabled and days_over > exclude_90_days:
            continue
        en_camino_exh[(pr["product_id"], pr["target_store_id"])] += rem

    reserved_pairs: Dict[Tuple[int, int], Dict[str, Any]] = {}
    reserved_slots_by_store_cat: Dict[Tuple[int, str], int] = defaultdict(int)
    for res in reservations:
        reserved_pairs[(res["enter_product_id"], res["store_id"])] = res
        reserved_slots_by_store_cat[(res["store_id"], res["category"])] += 1

    # Mapeo de ubicaciones
    floor_loc_to_store = {
        l["id"]: l["store_id"] for l in locations if l["location_type"] == "store_floor" and l["store_id"]
    }
    wh_loc_to_store = {
        l["id"]: l["store_id"] for l in locations if l["location_type"] == "store_warehouse" and l["store_id"]
    }
    cedis_loc_ids = {l["id"] for l in locations if l["location_type"] == "cedis"}
    repair_loc_ids = {l["id"] for l in locations if l["location_type"] == "reparaciones"}

    floor_qty_by_prod_store: Dict[int, Dict[int, float]] = defaultdict(lambda: defaultdict(float))
    wh_qty_by_prod_store: Dict[int, Dict[int, float]] = defaultdict(lambda: defaultdict(float))
    cedis_avail_by_prod: Dict[int, float] = defaultdict(float)
    repair_qty_by_prod: Dict[int, float] = defaultdict(float)
    occ_by_store_cat: Dict[Tuple[int, str], float] = defaultdict(float)

    # Parámetro por tienda "Bodega de tienda confiable" (Complemento 15 dic Sec. 2):
    # Mientras esté en No, piso y bodega de la tienda se suman (sin apartados) y todo cuenta como exhibido.
    store_wh_reliable: Dict[int, bool] = {
        st["id"]: is_store_warehouse_reliable(params, st.get("code")) for st in stores
    }

    for inv in inv_rows:
        pid = inv["product_id"]
        if pid not in products_by_id:
            continue
        lid = inv["location_id"]
        phys = float(inv["qty_physical"] or 0.0)
        resv = float(inv["qty_reserved"] or 0.0)
        avail = max(0.0, phys - resv)
        cat = products_by_id[pid]["category"]
        if lid in floor_loc_to_store:
            sid = floor_loc_to_store[lid]
            exh_q = avail
            floor_qty_by_prod_store[pid][sid] += exh_q
            occ_by_store_cat[(sid, cat)] += exh_q
        elif lid in wh_loc_to_store:
            sid = wh_loc_to_store[lid]
            if store_wh_reliable.get(sid, False):
                wh_qty_by_prod_store[pid][sid] += avail
            else:
                floor_qty_by_prod_store[pid][sid] += avail
                occ_by_store_cat[(sid, cat)] += avail
        elif lid in cedis_loc_ids:
            cedis_avail_by_prod[pid] += avail
        elif lid in repair_loc_ids:
            repair_qty_by_prod[pid] += phys

    capacities: Dict[Tuple[int, str], int] = {
        (c["store_id"], c["category"]): int(c["capacity_pieces"] or 0) for c in cap_rows
    }

    # Última fecha en que estuvo en piso en snapshots (para detectar "Dejó de exhibirse" si no hay evento)
    snap_floor_days = rows_to_dicts(
        conn.execute(
            """
            SELECT ds.product_id, l.store_id, MIN(ds.snapshot_date) AS first_snap,
                   MAX(ds.snapshot_date) AS last_snap, COUNT(*) AS snap_days
            FROM daily_snapshots ds
            JOIN locations l ON l.id = ds.location_id
            WHERE l.location_type = 'store_floor' AND ds.qty_physical > 0
            GROUP BY ds.product_id, l.store_id
            """
        ).fetchall()
    )
    snap_floor_info: Dict[Tuple[int, int], Dict[str, Any]] = {
        (r["product_id"], r["store_id"]): r for r in snap_floor_days
    }
    last_snap_floor_by_prod: Dict[int, str] = {}
    last_snap_floor_by_prod_store: Dict[Tuple[int, int], str] = {}
    for r in snap_floor_days:
        pid_r = r["product_id"]
        sid_r = r["store_id"]
        ls = r["last_snap"]
        if ls:
            if pid_r not in last_snap_floor_by_prod or ls > last_snap_floor_by_prod[pid_r]:
                last_snap_floor_by_prod[pid_r] = ls
            last_snap_floor_by_prod_store[(pid_r, sid_r)] = ls

    # Primer snapshot en bodega de tienda por (product_id, store_id)
    snap_wh_rows = rows_to_dicts(
        conn.execute(
            """
            SELECT ds.product_id, l.store_id, MIN(ds.snapshot_date) AS first_wh_snap
            FROM daily_snapshots ds
            JOIN locations l ON l.id = ds.location_id
            WHERE l.location_type = 'store_warehouse' AND (ds.qty_physical - ds.qty_reserved) > 0
            GROUP BY ds.product_id, l.store_id
            """
        ).fetchall()
    )
    first_wh_snap_by_prod_store: Dict[Tuple[int, int], str] = {
        (r["product_id"], r["store_id"]): r["first_wh_snap"] for r in snap_wh_rows if r["first_wh_snap"]
    }

    # Indexar floor_display_events (entrada_piso, salida_piso y recepcion_inicial) + tabla precalculada floor_tenure
    last_entry_event_by_prod_store: Dict[Tuple[int, int], str] = {}
    last_exit_event_by_prod: Dict[int, str] = {}
    last_exit_event_by_prod_store: Dict[Tuple[int, int], str] = {}
    first_recv_event_by_prod: Dict[int, str] = {}
    for ev in floor_events:
        epid = ev["product_id"]
        esid = ev.get("store_id")
        etype = ev["event_type"]
        edate = ev["event_date"]
        if not edate:
            continue
        if etype == "entrada_piso" and esid is not None:
            k = (epid, esid)
            if k not in last_entry_event_by_prod_store or edate > last_entry_event_by_prod_store[k]:
                last_entry_event_by_prod_store[k] = edate
        elif etype == "salida_piso":
            if epid not in last_exit_event_by_prod or edate > last_exit_event_by_prod[epid]:
                last_exit_event_by_prod[epid] = edate
            if esid is not None:
                k = (epid, esid)
                if k not in last_exit_event_by_prod_store or edate > last_exit_event_by_prod_store[k]:
                    last_exit_event_by_prod_store[k] = edate
        elif etype == "recepcion_inicial":
            if epid not in first_recv_event_by_prod or edate < first_recv_event_by_prod[epid]:
                first_recv_event_by_prod[epid] = edate

    tenure_by_prod_store: Dict[Tuple[int, int], Dict[str, Any]] = {}
    try:
        for tr in rows_to_dicts(conn.execute("SELECT * FROM floor_tenure").fetchall()):
            tenure_by_prod_store[(int(tr["product_id"]), int(tr["store_id"]))] = tr
    except sqlite3.OperationalError:
        pass

    # Mapa de sets para verificar exhibición completa de sets (Complemento Sec. 2 pág. 2)
    sets_members_map: Dict[str, List[Tuple[int, int]]] = defaultdict(list)
    seen_sm = set()
    for sm in set_memberships:
        if sm["product_id"] in products_by_id:
            sets_members_map[sm["set_number"]].append((sm["product_id"], max(1, int(sm["qty_per_set"] or 1))))
            seen_sm.add((sm["set_number"], sm["product_id"]))
    for p in products:
        sn = (p.get("set_number") or "").strip()
        if sn and (sn, p["id"]) not in seen_sm:
            sets_members_map[sn].append((p["id"], max(1, int(p.get("set_qty_per_set") or 1))))
    multi_sets = {sn: mems for sn, mems in sets_members_map.items() if len(mems) >= 2}
    prod_to_sets: Dict[int, List[str]] = defaultdict(list)
    for sn, mems in multi_sets.items():
        for mpid, _ in mems:
            prod_to_sets[mpid].append(sn)

    # Precalcular si cada set tiene al menos 1 set completo en piso en alguna tienda
    set_is_complete_on_floor: Dict[str, bool] = {}
    for sn, mems in multi_sets.items():
        complete_any_store = False
        for st in stores:
            sid_s = st["id"]
            if all(floor_qty_by_prod_store[mpid].get(sid_s, 0.0) >= qps for mpid, qps in mems):
                complete_any_store = True
                break
        set_is_complete_on_floor[sn] = complete_any_store

    # Días en reparación (desde primer snapshot en reparaciones)
    snap_repairs = rows_to_dicts(
        conn.execute(
            """
            SELECT ds.product_id, MIN(ds.snapshot_date) AS first_repair_date, COUNT(*) AS repair_days
            FROM daily_snapshots ds
            JOIN locations l ON l.id = ds.location_id
            WHERE l.location_type = 'reparaciones' AND ds.qty_physical > 0
            GROUP BY ds.product_id
            """
        ).fetchall()
    )
    repair_days_by_prod: Dict[int, int] = {
        r["product_id"]: int(r["repair_days"] or 0) for r in snap_repairs
    }

    sales_by_prod = sales_result["by_product"]
    subcats = sales_result["subcategories"]

    # 1. Calcular tiendas permitidas y días en piso sin venta por producto y tienda
    exceptions_by_prod: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for ex in exceptions:
        exceptions_by_prod[ex["product_id"]].append(ex)

    allowed_by_prod: Dict[int, Dict[int, Dict[str, Any]]] = {}
    days_no_sale_by_prod_store: Dict[int, Dict[int, int]] = defaultdict(dict)
    max_days_no_sale_by_prod: Dict[int, int] = {}
    mandatory_count_by_store_cat: Dict[Tuple[int, str], int] = defaultdict(int)

    for p in products:
        pid = p["id"]
        cat = p["category"]
        allowed_map = compute_allowed_stores(p, stores, exceptions_by_prod.get(pid, []), as_of)
        allowed_by_prod[pid] = allowed_map
        s_info = sales_by_prod.get(pid, {})
        per_store_sales = s_info.get("per_store_sales", {})

        max_dns = 0
        for sid, ainfo in allowed_map.items():
            if ainfo["obligation"] == "obligatoria":
                mandatory_count_by_store_cat[(sid, cat)] += 1

            on_floor = floor_qty_by_prod_store[pid].get(sid, 0.0) > 0
            if not on_floor:
                days_no_sale_by_prod_store[pid][sid] = 0
                continue

            sf = snap_floor_info.get((pid, sid))
            snap_days = int(sf["snap_days"] or 0) if sf else 0
            tenure_row = tenure_by_prod_store.get((pid, sid))
            tenure_start = parse_date(tenure_row.get("current_streak_start_date")) if tenure_row else None
            last_entry_dt = parse_date(last_entry_event_by_prod_store.get((pid, sid)))
            last_exit_st_dt = parse_date(last_exit_event_by_prod_store.get((pid, sid)))
            # Si hay reingreso registrado posterior a una salida, usar la fecha de inicio de la racha actual (sin inflar antigüedad)
            effective_exh = tenure_start
            if effective_exh is None and last_entry_dt is not None:
                if last_exit_st_dt is None or last_entry_dt >= last_exit_st_dt:
                    effective_exh = last_entry_dt
            if effective_exh is None:
                effective_exh = parse_date(p.get("first_exhibition_date"))
            last_sale_str = (per_store_sales.get(sid) or {}).get("last_sale_date")
            last_sale_dt = parse_date(last_sale_str)
            if effective_exh:
                days_since_exh = max(0, (as_of - effective_exh).days)
                if last_sale_dt:
                    dns = min(days_since_exh, max(0, (as_of - last_sale_dt).days))
                else:
                    dns = days_since_exh
            else:
                # Sin fecha de primera exhibición (arranque con foto diaria real): no inventar días previos al inicio de la foto diaria
                if last_sale_dt:
                    dns = min(snap_days, max(0, (as_of - last_sale_dt).days))
                else:
                    dns = snap_days
            days_no_sale_by_prod_store[pid][sid] = dns
            if dns > max_dns:
                max_dns = dns
        max_days_no_sale_by_prod[pid] = max_dns

    # 1B. "Días en almacén sin exhibirse" (Complemento 11 dic Sec. 2 y Sec. 5)
    unexh_amber_days = int(params("unexhibited_amber_days"))
    unexh_red_days = int(params("unexhibited_red_days"))
    boot_date_param = parse_date(params("floor_counter_boot_date")) or as_of

    unexhibited_by_prod: Dict[int, Dict[str, Any]] = {}
    for p in products:
        pid = p["id"]
        status = p["status"]
        sup = suppliers.get(p["supplier_id"], {"origin": "nacional", "name": ""})
        landed_cost = compute_product_costs(p, sup, params)["landed_cost"]

        # Existencia en CEDIS (+ bodegas de tiendas confiables; cuando confiable=No, mide solo CEDIS — Sec. 2)
        cedis_av = float(cedis_avail_by_prod.get(pid, 0.0))
        store_wh_map = wh_qty_by_prod_store.get(pid, {})
        wh_total_av = sum(
            float(q) for sid_w, q in store_wh_map.items() if q > 0 and store_wh_reliable.get(sid_w, False)
        )
        warehouse_qty_total = cedis_av + wh_total_av

        ccat = resolve_product_category(p)
        skip_unexh_counter = (
            ccat in NO_EXHIBITION_CATEGORIES
            or (status in NO_UNEXHIBITED_COUNTER_STATUSES and ccat not in ("TOP", "EXMAE"))
        )
        # Por tienda: días en la bodega de ESA tienda sin pasar a su piso (solo si esa tienda tiene bodega confiable = Sí)
        store_bodega_unexh: Dict[int, Dict[str, Any]] = {}
        if not skip_unexh_counter:
            for st in stores:
                sid = st["id"]
                if not store_wh_reliable.get(sid, False):
                    continue
                wh_q = float(store_wh_map.get(sid, 0.0))
                fl_q = float(floor_qty_by_prod_store[pid].get(sid, 0.0))
                if wh_q > 0 and fl_q <= 0:
                    st_exit = parse_date(last_exit_event_by_prod_store.get((pid, sid)))
                    if st_exit is None:
                        ls_st = parse_date(last_snap_floor_by_prod_store.get((pid, sid)))
                        if ls_st and ls_st < as_of:
                            st_exit = ls_st
                    if st_exit:
                        st_days = max(0, (as_of - st_exit).days)
                        st_var = "Dejó de exhibirse"
                    else:
                        ref_d = (
                            parse_date(p.get("first_received_date"))
                            or parse_date(first_recv_event_by_prod.get(pid))
                            or parse_date(first_wh_snap_by_prod_store.get((pid, sid)))
                            or parse_date(p.get("floor_boot_date"))
                            or boot_date_param
                        )
                        st_days = max(0, (as_of - ref_d).days)
                        st_var = "Nunca exhibido" if (p.get("first_received_date") or first_recv_event_by_prod.get(pid)) else "sin historia previa"
                    store_bodega_unexh[sid] = {
                        "store_id": sid,
                        "store_code": st["code"],
                        "store_name": st["name"],
                        "days": st_days,
                        "variant": st_var,
                        "qty": int(round(wh_q)),
                        "money_stopped": round(wh_q * landed_cost, 2),
                    }

        # Fuera de contador: SPEC, PROJECT, TALLER, SERV, ARCHIVADO (y legados Bajo pedido/Baja/Sustituto)
        if skip_unexh_counter:
            unexhibited_by_prod[pid] = {
                "applies": False,
                "days_without_display": None,
                "unexhibited_variant": None,
                "unexhibited_no_prior_history": False,
                "unexhibited_qty": 0,
                "unexhibited_money_stopped": 0.0,
                "unexhibited_color": "gris",
                "unexhibited_action": "Ninguna",
                "store_bodega_unexhibited_days": {},
            }
            continue

        # Determinar si está exhibido (para sets: solo si está completo en piso de alguna tienda)
        p_sets = prod_to_sets.get(pid)
        if p_sets:
            is_exhibited_net = any(set_is_complete_on_floor.get(sn, False) for sn in p_sets)
        else:
            is_exhibited_net = sum(floor_qty_by_prod_store[pid].values()) > 0

        if is_exhibited_net:
            # Contador en cero y fuera de la vista "Sin exhibir"
            unexhibited_by_prod[pid] = {
                "applies": False,
                "days_without_display": 0,
                "unexhibited_variant": None,
                "unexhibited_no_prior_history": False,
                "unexhibited_qty": 0,
                "unexhibited_money_stopped": 0.0,
                "unexhibited_color": "verde",
                "unexhibited_action": "Ninguna",
                "store_bodega_unexhibited_days": store_bodega_unexh,
            }
            continue

        if warehouse_qty_total <= 0:
            unexhibited_by_prod[pid] = {
                "applies": False,
                "days_without_display": None,
                "unexhibited_variant": None,
                "unexhibited_no_prior_history": False,
                "unexhibited_qty": 0,
                "unexhibited_money_stopped": 0.0,
                "unexhibited_color": "gris",
                "unexhibited_action": "Ninguna",
                "store_bodega_unexhibited_days": store_bodega_unexh,
            }
            continue

        # Existencia > 0 en CEDIS/bodega y 0 en piso (o set incompleto en piso)
        last_exit_dt = parse_date(p.get("last_floor_exit_date")) or parse_date(last_exit_event_by_prod.get(pid))
        if last_exit_dt is None:
            ls_snap = parse_date(last_snap_floor_by_prod.get(pid))
            if ls_snap and ls_snap < as_of:
                last_exit_dt = ls_snap

        first_recv_dt = parse_date(p.get("first_received_date")) or parse_date(first_recv_event_by_prod.get(pid))
        if last_exit_dt is not None:
            d_unexh = max(0, (as_of - last_exit_dt).days)
            variant = "Dejó de exhibirse"
            no_prior = False
        elif first_recv_dt is not None and not bool(p.get("unexhibited_since_boot")):
            d_unexh = max(0, (as_of - first_recv_dt).days)
            variant = "Nunca exhibido"
            no_prior = False
        else:
            boot_dt = parse_date(p.get("floor_boot_date")) or boot_date_param
            d_unexh = max(0, (as_of - boot_dt).days)
            variant = "sin historia previa"
            no_prior = True

        money_stopped = round(warehouse_qty_total * landed_cost, 2)
        if d_unexh >= unexh_red_days:
            u_color = "rojo"
            u_action = "Exhibir"
        elif d_unexh >= unexh_amber_days:
            u_color = "ámbar"
            u_action = "Proponer en el siguiente intercambio"
        else:
            u_color = "verde"
            u_action = "Ninguna"

        unexhibited_by_prod[pid] = {
            "applies": True,
            "days_without_display": d_unexh,
            "unexhibited_variant": variant,
            "unexhibited_no_prior_history": no_prior,
            "unexhibited_qty": int(round(warehouse_qty_total)),
            "unexhibited_money_stopped": money_stopped,
            "unexhibited_color": u_color,
            "unexhibited_action": u_action,
            "store_bodega_unexhibited_days": store_bodega_unexh,
        }

    # 2. Ocupación vs capacidad por tienda y categoría
    store_occupation: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    store_has_space: Dict[Tuple[int, str], bool] = {}
    categories_all = sorted({p["category"] for p in products} | {c["category"] for c in cap_rows})

    for st in stores:
        sid = st["id"]
        for cat in categories_all:
            cap = capacities.get((sid, cat), 0)
            occ = int(round(occ_by_store_cat.get((sid, cat), 0.0)))
            rsv = reserved_slots_by_store_cat.get((sid, cat), 0)
            mand = mandatory_count_by_store_cat.get((sid, cat), 0)
            free_slots = max(0, cap - occ - rsv)
            store_has_space[(sid, cat)] = (cap == 0) or (free_slots > 0)
            pct = round((occ / cap * 100.0), 1) if cap > 0 else 0.0
            store_occupation[sid].append({
                "store_id": sid,
                "store_name": st["name"],
                "category": cat,
                "occupied_pieces": occ,
                "reserved_slots": rsv,
                "capacity_pieces": cap,
                "free_slots": free_slots,
                "occupancy_pct": pct,
                "mandatory_products_count": mand,
                "mandatory_exceeds_capacity": cap > 0 and mand > cap,
            })

    # 3. Evaluación de productos en Prueba (PM Sec. 9.6)
    trial_duration = int(params("trial_duration_days"))
    trial_ratio_pct = float(params("trial_to_maestra_ratio_pct"))
    trial_ext_days = int(params("trial_extension_days"))
    trial_eval_by_prod: Dict[int, Dict[str, Any]] = {}

    # Identificar el Maestra de menor rotación por subcategoría (candidato a salir si Prueba pasa)
    worst_maestra_by_subcat: Dict[Optional[int], Optional[Dict[str, Any]]] = {}
    for sc_id in subcats:
        maestra_prods = [
            p for p in products
            if p.get("top_subcategory_id") == sc_id and p["status"] == "Maestra"
            and not sales_by_prod.get(p["id"], {}).get("is_top", False)
        ]
        if maestra_prods:
            maestra_prods.sort(
                key=lambda x: (
                    sales_by_prod.get(x["id"], {}).get("pieces_per_month_exhibited_6m_numeric", 0.0),
                    sales_by_prod.get(x["id"], {}).get("units_12m_clean", 0.0),
                )
            )
            wm = maestra_prods[0]
            worst_maestra_by_subcat[sc_id] = {"product_id": wm["id"], "sku": wm["sku"], "name": wm["name"]}
        else:
            worst_maestra_by_subcat[sc_id] = None

    for p in products:
        ccat = resolve_product_category(p)
        is_active_new = (
            p["status"] == "Prueba"
            or (
                ccat == "NEW"
                and (
                    p["status"] not in ("Candidato", "Sin definir")
                    or bool(p.get("onboarding_approved"))
                )
                and bool(p.get("trial_start_date") or p.get("first_exhibition_date") or p.get("creata_category") == "NEW")
            )
        )
        if not is_active_new or (p["status"] in ("Candidato", "Sin definir") and not p.get("first_exhibition_date") and not p.get("trial_start_date")):
            continue
        pid = p["id"]
        start_dt = parse_date(p.get("trial_start_date")) or parse_date(p.get("first_exhibition_date"))
        elapsed = (as_of - start_dt).days if start_dt else 0
        sc_id = p.get("top_subcategory_id")
        sc_top_avg = (subcats.get(sc_id) or {}).get("top_avg_pieces_per_month_exhibited", 1.0) or 1.0
        prod_rate = sales_by_prod.get(pid, {}).get("pieces_per_month_exhibited_6m_numeric", 0.0)
        if prod_rate <= 0:
            prod_rate = sales_by_prod.get(pid, {}).get("avg_monthly_sales", 0.0)
        ratio = round((prod_rate / sc_top_avg) * 100.0, 1) if sc_top_avg > 0 else 0.0
        at_close = elapsed >= trial_duration
        passed = ratio >= trial_ratio_pct

        if passed:
            recommendation = "Pasar a Maestra"
            exit_candidate = worst_maestra_by_subcat.get(sc_id)
        elif at_close:
            recommendation = f"Extender {trial_ext_days} días en otra tienda o salir"
            exit_candidate = None
        else:
            recommendation = f"En prueba (faltan {max(0, trial_duration - elapsed)} días)"
            exit_candidate = None

        trial_eval_by_prod[pid] = {
            "product_id": pid,
            "days_elapsed": elapsed,
            "duration_days": trial_duration,
            "at_close": at_close,
            "ready_for_decision": at_close,
            "product_rate": round(prod_rate, 2),
            "subcat_top_avg_rate": round(sc_top_avg, 2),
            "ratio_pct": ratio,
            "threshold_pct": trial_ratio_pct,
            "passed": passed,
            "recommendation": recommendation,
            "proposed_maestra_exit": exit_candidate,
        }

    # 4. Sugeridos semanales Sale y Entra por tienda (PM Sec. 9.6 + Complemento 11 dic Sec. 2 + DOC 4 Sec. 5.7)
    rez_cand_days = int(params("rezagado_candidate_days"))
    suggested_out_by_store: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    suggested_in_by_store: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    top_missing_by_store: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    unattended_red_unexhibited_by_store: Dict[int, int] = defaultdict(int)
    exit_candidates_by_store_cat: Dict[Tuple[int, str], List[Dict[str, Any]]] = defaultdict(list)

    for st in stores:
        sid = st["id"]
        # Productos permitidos con stock en CEDIS y NO en piso en esta tienda
        cedis_candidates_by_cat: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for p in products:
            pid = p["id"]
            ainfo = allowed_by_prod[pid][sid]
            if not ainfo["allowed"]:
                continue
            on_floor = floor_qty_by_prod_store[pid].get(sid, 0.0) > 0
            if not on_floor and (cedis_avail_by_prod.get(pid, 0.0) > 0 or wh_qty_by_prod_store[pid].get(sid, 0.0) > 0):
                cedis_candidates_by_cat[p["category"]].append(p)

        # Evaluar SALE
        for p in products:
            pid = p["id"]
            if floor_qty_by_prod_store[pid].get(sid, 0.0) <= 0:
                continue
            ccat = resolve_product_category(p)
            # NEW / Prueba: prioridad en piso y NO se mueve durante ventana de prueba (DOC 4 Sec. 5.7)
            if ccat == "NEW" or p["status"] == "Prueba":
                te = trial_eval_by_prod.get(pid)
                if te is None or not te["at_close"]:
                    continue

            cat = p["category"]
            dns = days_no_sale_by_prod_store[pid].get(sid, 0)
            s_info = sales_by_prod.get(pid, {})
            has_backup = (
                cedis_avail_by_prod.get(pid, 0.0) > 0
                or wh_qty_by_prod_store[pid].get(sid, 0.0) > 0
            )

            # Caso A: >= 100 días en piso sin venta aquí
            if dns >= rez_cand_days:
                # Buscar si rota en otra tienda
                other_stores_rot = [
                    (osid, odata["units_6m"])
                    for osid, odata in s_info.get("per_store_sales", {}).items()
                    if osid != sid and (odata["units_6m"] > 0 or odata.get("units_12m", 0) > 0)
                ]
                other_stores_rot.sort(key=lambda x: x[1], reverse=True)
                if other_stores_rot:
                    target_sid, target_u = other_stores_rot[0]
                    target_name = stores_by_id[target_sid]["name"]
                    reason = (
                        f"{dns} días en piso sin venta en {st['name']}; "
                        f"en {target_name} vendió {int(round(target_u))} pzas en 6 meses. Sugerido: traslado."
                    )
                    action_type = "traslado_otra_tienda"
                elif ccat == "DESCON":
                    # DESCON: conserva exhibición hasta agotar; intercambio solo hacia tienda donde rota u outlet
                    reason = f"{dns} días en piso sin venta en {st['name']}; enviar a outlet."
                    action_type = "enviar_a_outlet"
                else:
                    reason = f"{dns} días en piso sin venta en {st['name']}; liberar espacio."
                    action_type = "salir_sin_venta"
                item = {
                    "product_id": pid,
                    "sku": p["sku"],
                    "name": p["name"],
                    "category": cat,
                    "status": p["status"],
                    "creata_category": ccat,
                    "days_on_floor_no_sale": dns,
                    "action_type": action_type,
                    "reason": reason,
                }
                suggested_out_by_store[sid].append(item)
                exit_candidates_by_store_cat[(sid, cat)].append(item)
                continue

            # Caso B: Exhibido sin respaldo ni por llegar (NO saca a TOP, EXMAE ni DESCON que conserva piso hasta agotar)
            if (
                not has_backup
                and cedis_candidates_by_cat.get(cat)
                and p["status"] not in ("Maestra",)
                and ccat not in ("TOP", "EXMAE", "DESCON", "NEW")
            ):
                item = {
                    "product_id": pid,
                    "sku": p["sku"],
                    "name": p["name"],
                    "category": cat,
                    "status": p["status"],
                    "creata_category": ccat,
                    "days_on_floor_no_sale": dns,
                    "action_type": "sin_respaldo",
                    "reason": (
                        f"Exhibido sin respaldo en CEDIS ni bodega; hay "
                        f"{len(cedis_candidates_by_cat[cat])} productos permitidos con stock en CEDIS."
                    ),
                }
                suggested_out_by_store[sid].append(item)
                exit_candidates_by_store_cat[(sid, cat)].append(item)

        # Evaluar ENTRA y TOP FALTANTES
        enter_candidates = []
        for p in products:
            pid = p["id"]
            ainfo = allowed_by_prod[pid][sid]
            if not ainfo["allowed"]:
                continue
            if floor_qty_by_prod_store[pid].get(sid, 0.0) > 0:
                continue
            ccat = resolve_product_category(p)
            s_info = sales_by_prod.get(pid, {})
            # DESCON: intercambio solo hacia tienda donde rota (no meter a piso de tienda sin rotación)
            if ccat == "DESCON":
                st_sales_here = (s_info.get("per_store_sales") or {}).get(sid, {})
                if float(st_sales_here.get("units_6m") or 0.0) <= 0 and float(st_sales_here.get("units_12m") or 0.0) <= 0:
                    continue

            is_top = bool(ccat == "TOP" or s_info.get("is_top", False))
            cedis_qty = cedis_avail_by_prod.get(pid, 0.0)
            wh_qty = wh_qty_by_prod_store[pid].get(sid, 0.0)
            other_rate = s_info.get("pieces_per_month_exhibited_6m_numeric", 0.0) or s_info.get("avg_monthly_sales", 0.0)

            if is_top:
                top_missing_by_store[sid].append({
                    "product_id": pid,
                    "sku": p["sku"],
                    "name": p["name"],
                    "category": p["category"],
                    "cedis_available": int(round(cedis_qty)),
                    "store_warehouse_available": int(round(wh_qty)),
                    "other_stores_monthly_rate": round(other_rate, 1),
                    "reason": (
                        f"Top de la categoría permitido en {st['name']} y no está en piso"
                        + (f" ({int(round(cedis_qty))} pzas en CEDIS)." if cedis_qty > 0 else " (sin respaldo en CEDIS).")
                    ),
                })

            unexh = unexhibited_by_prod.get(pid, {})
            d_unexh = unexh.get("days_without_display")
            u_color = unexh.get("unexhibited_color", "gris")
            if u_color == "rojo" and (cedis_qty > 0 or wh_qty > 0):
                unattended_red_unexhibited_by_store[sid] += 1

            if cedis_qty > 0 or wh_qty > 0:
                cat = p["category"]
                has_sp = store_has_space.get((sid, cat), True)
                has_exit = len(exit_candidates_by_store_cat.get((sid, cat), [])) > 0
                if is_top or ccat == "NEW" or has_sp or has_exit:
                    # Orden exacto Complemento Sec. 2 + DOC 4 Sec. 5.7:
                    # 0 = TOP obligatorio, 1 = NEW (prioridad para entrar a piso), 2 = EXMAE obligatoria, 3 = LINE/DESCON permitidos
                    if is_top and ainfo["obligation"] == "obligatoria":
                        priority = 0
                    elif ccat == "NEW" or ainfo["obligation"] == "prueba":
                        priority = 1
                    elif ainfo["obligation"] == "obligatoria":
                        priority = 2
                    else:
                        priority = 3
                    d_sort = int(d_unexh) if d_unexh is not None else -1
                    if priority == 0:
                        reason = f"Top obligatorio, {int(round(cedis_qty + wh_qty))} pzas disponibles, falta en piso."
                    elif priority == 1:
                        reason = f"Nuevo en evaluación (prioridad para entrar a piso), {int(round(cedis_qty + wh_qty))} pzas disponibles."
                    elif priority == 2:
                        reason = f"Exhibición Maestra obligatoria, {int(round(cedis_qty + wh_qty))} pzas disponibles, falta en piso."
                    elif d_unexh is not None and d_unexh > 0:
                        reason = (
                            f"Lleva {d_unexh} días sin exhibirse ({unexh.get('unexhibited_variant') or 'en almacén'}); "
                            f"{int(round(cedis_qty + wh_qty))} pzas disponibles."
                        )
                    else:
                        reason = f"Rota a {other_rate:.1f} pzas/mes exhibido en otras tiendas; {int(round(cedis_qty + wh_qty))} pzas disponibles."
                    st_bod = (unexh.get("store_bodega_unexhibited_days") or {}).get(sid)
                    enter_candidates.append({
                        "priority": priority,
                        "days_sort": d_sort,
                        "other_rate": other_rate,
                        "product_id": pid,
                        "sku": p["sku"],
                        "name": p["name"],
                        "category": cat,
                        "creata_category": ccat,
                        "is_top": is_top,
                        "obligation": ainfo["obligation"],
                        "cedis_available": int(round(cedis_qty)),
                        "store_warehouse_available": int(round(wh_qty)),
                        "days_without_display": d_unexh,
                        "unexhibited_variant": unexh.get("unexhibited_variant"),
                        "unexhibited_color": u_color,
                        "unexhibited_money_stopped": unexh.get("unexhibited_money_stopped", 0.0),
                        "store_bodega_unexhibited_days": st_bod["days"] if st_bod else 0,
                        "reason": reason,
                    })

        enter_candidates.sort(key=lambda x: (x["priority"], -x["days_sort"], -x["other_rate"]))
        suggested_in_by_store[sid] = enter_candidates[:30]

    # 5. Estado en cada tienda por producto (PM Sec. 16 p. 26: En piso, Falta, Sin espacio, En camino, No aplica)
    store_status_by_prod: Dict[int, Dict[int, Dict[str, Any]]] = {}
    for p in products:
        pid = p["id"]
        cat = p["category"]
        per_store: Dict[int, Dict[str, Any]] = {}
        for st in stores:
            sid = st["id"]
            ainfo = allowed_by_prod[pid][sid]
            f_qty = floor_qty_by_prod_store[pid].get(sid, 0.0)
            wh_qty = wh_qty_by_prod_store[pid].get(sid, 0.0)
            in_transit = en_camino_exh.get((pid, sid), 0.0) > 0 or (pid, sid) in reserved_pairs
            has_sp = store_has_space.get((sid, cat), True) or len(exit_candidates_by_store_cat.get((sid, cat), [])) > 0

            if f_qty > 0:
                st_label = "En piso"
            elif not ainfo["allowed"]:
                st_label = "No aplica"
            elif in_transit:
                st_label = "En camino"
            elif not has_sp:
                st_label = "Sin espacio"
            else:
                st_label = "Falta"

            exit_c = (exit_candidates_by_store_cat.get((sid, cat)) or [None])[0]
            per_store[sid] = {
                "store_id": sid,
                "store_code": st["code"],
                "store_name": st["name"],
                "allowed": ainfo["allowed"],
                "obligation": ainfo["obligation"],
                "state": st_label,
                "floor_qty": int(round(f_qty)),
                "warehouse_qty": int(round(wh_qty)),
                "days_on_floor_no_sale": days_no_sale_by_prod_store[pid].get(sid, 0),
                "has_space_or_exit": has_sp,
                "exit_candidate": (
                    {"product_id": exit_c["product_id"], "sku": exit_c["sku"], "name": exit_c["name"]}
                    if (exit_c and ainfo["allowed"])
                    else None
                ),
            }
        store_status_by_prod[pid] = per_store

    # 6. Comparativa Nuevo contra viejo (PM Sec. 9.6)
    substitute_comparisons: Dict[int, Dict[str, Any]] = {}
    for p in products:
        rep_id = p.get("replaces_product_id")
        if not rep_id or rep_id not in products_by_id:
            continue
        pid = p["id"]
        old_p = products_by_id[rep_id]
        new_s = sales_by_prod.get(pid, {})
        old_s = sales_by_prod.get(rep_id, {})

        new_first = parse_date(p.get("first_exhibition_date"))
        age_days = max(30, (as_of - new_first).days) if new_first else 90
        new_rate = new_s.get("pieces_per_month_exhibited_6m_numeric", 0.0) or new_s.get("avg_monthly_sales", 0.0)
        old_rate = old_s.get("pieces_per_month_exhibited_12m_numeric", 0.0) or old_s.get("avg_monthly_sales", 0.0)
        new_disc = new_s.get("avg_discount_6m", float(p.get("current_discount_pct") or 20.0))
        old_disc = old_s.get("avg_discount_12m", float(old_p.get("current_discount_pct") or 20.0))
        new_margin = new_s.get("margin_generated_12m", 0.0)
        old_margin = old_s.get("margin_generated_12m", 0.0)

        new_stores_rot = [
            d["store_name"] for d in (new_s.get("per_store_sales") or {}).values() if d["units_12m"] > 0
        ]
        old_stores_rot = [
            d["store_name"] for d in (old_s.get("per_store_sales") or {}).values() if d["units_12m"] > 0
        ]

        if old_rate > 0:
            ratio = new_rate / old_rate
            if ratio >= 1.10:
                rating = "mejor"
            elif ratio <= 0.90:
                rating = "peor"
            else:
                rating = "igual"
        else:
            rating = "mejor" if new_rate > 0 else "igual"

        substitute_comparisons[pid] = {
            "new_product_id": pid,
            "new_sku": p["sku"],
            "new_name": p["name"],
            "old_product_id": rep_id,
            "old_sku": old_p["sku"],
            "old_name": old_p["name"],
            "comparison_age_days": age_days,
            "new_rate": round(new_rate, 2),
            "old_rate": round(old_rate, 2),
            "new_avg_discount": round(new_disc, 1),
            "old_avg_discount": round(old_disc, 1),
            "new_margin_generated": round(new_margin, 2),
            "old_margin_generated": round(old_margin, 2),
            "new_stores_rotating": new_stores_rot,
            "old_stores_rotating": old_stores_rot,
            "rating": rating,
            "comment": (
                f"A {age_days} días de edad, {p['name']} rota {new_rate:.1f} pzas/mes vs "
                f"{old_rate:.1f} pzas/mes de {old_p['name']} ({rating})."
            ),
        }

    return {
        "stores": stores,
        "store_occupation": dict(store_occupation),
        "allowed_by_product": allowed_by_prod,
        "store_status_by_product": store_status_by_prod,
        "days_no_sale_by_product_store": dict(days_no_sale_by_prod_store),
        "max_days_no_sale_by_product": max_days_no_sale_by_prod,
        "unexhibited_by_product": unexhibited_by_prod,
        "unattended_red_unexhibited_by_store": dict(unattended_red_unexhibited_by_store),
        "repair_qty_by_product": dict(repair_qty_by_prod),
        "repair_days_by_product": repair_days_by_prod,
        "trial_eval_by_product": trial_eval_by_prod,
        "suggested_out_by_store": dict(suggested_out_by_store),
        "suggested_in_by_store": dict(suggested_in_by_store),
        "top_missing_by_store": dict(top_missing_by_store),
        "substitute_comparisons": substitute_comparisons,
    }


def _sem(color: str, label: str, detail: str, action: Optional[str] = None) -> Dict[str, Any]:
    return {
        "color": color,
        "label": label,
        "icon": SEMAPHORE_ICONS[color],
        "detail": detail,
        "action": action if color == "rojo" else None,
    }


def evaluate_semaphores_and_alerts(
    product: Dict[str, Any],
    sales_info: Dict[str, Any],
    repl_info: Dict[str, Any],
    disc_info: Dict[str, Any],
    exh_state: Dict[str, Any],
    budget_cat_info: Optional[Dict[str, Any]],
    params: ParamResolver,
    has_photos: Dict[str, bool],
    as_of: date,
) -> Dict[str, Any]:
    """Calcula los 9 indicadores de Semáforo (PM Sec. 8) y todas las alertas (PM Sec. 9.7 + 16 + D2)."""
    pid = product["id"]
    cat = product["category"]
    status = product["status"]
    ccat = repl_info.get("creata_category") or sales_info.get("creata_category") or resolve_product_category(product)
    days_per_month = float(params("days_per_month"))

    avail_amber = int(params("semaphore_availability_amber_days", category=cat))
    top_alert_cov_days = int(params("cat_top_alert_coverage_days", category=cat, default=30) or 30)
    overstock_days = int(params("overstock_days", category=cat))
    excess_red_days = int(params("semaphore_excess_red_days", category=cat))
    floor_amber_days = int(params("semaphore_floor_amber_days", category=cat))
    rez_cand_days = int(params("rezagado_candidate_days", category=cat))
    baja_days = int(params("baja_suggestion_days", category=cat))
    margin_green_pct = float(params("semaphore_margin_green_pct", category=cat))
    margin_floor_pct = float(params("maestra_min_margin_pct", category=cat))
    budget_amber_pct = float(params("semaphore_budget_amber_pct", category=cat))
    trial_amber_pct = float(params("semaphore_trial_amber_pct", category=cat))
    trial_pass_pct = float(params("trial_to_maestra_ratio_pct", category=cat))
    repair_amber_days = int(params("semaphore_repair_amber_days", category=cat))
    repair_red_days = int(params("repair_alert_days", category=cat))
    new_days = int(params("new_product_inheritance_days", category=cat))

    cov_months = repl_info.get("coverage_months")
    cov_days = (cov_months * days_per_month) if cov_months is not None else None
    lead_days = int(repl_info.get("lead_time_days") or 0)
    next_arrival_days = repl_info.get("next_arrival_days")
    horizon_days = next_arrival_days if next_arrival_days is not None else lead_days
    avail_today = float(repl_info.get("available_today") or 0.0)
    incoming_qty = float(repl_info.get("incoming_for_inventory") or 0.0)
    suggested_qty = int(repl_info.get("suggested_order_qty") or 0)
    missing_req = repl_info.get("missing_required_fields") or []
    is_top = bool(ccat == "TOP" or sales_info.get("is_top", False))

    # 1. Disponibilidad
    if missing_req or (status in ("Candidato", "Sin definir") and not product.get("creata_category")):
        ind_disp = _sem("gris", "Sin datos", "Faltan datos obligatorios para evaluar disponibilidad.")
    elif ccat in ("DESCON", "SPEC", "PROJECT", "TALLER", "SERV", "ARCHIVADO") or status in ("Rezagado", "Outlet", "Baja", "Bajo pedido"):
        ind_disp = _sem("verde", "No aplica", f"Categoría {ccat} fuera de resurtido.")
    elif ccat == "NEW":
        ind_disp = _sem("verde", "En evaluación", "Producto NEW sin resurtido automático durante prueba.")
    else:
        has_demand = sales_info.get("weighted_monthly_demand", 0.0) > 0 or sales_info.get("units_12m_clean", 0.0) > 0
        if avail_today <= 0 and has_demand:
            # Regla 17.4: si sugerido == 0 porque orden viene tarde -> "Dar seguimiento"
            act = "Dar seguimiento" if (suggested_qty == 0 and incoming_qty > 0) else "Pedir"
            ind_disp = _sem("rojo", "Sin existencia", "0 piezas disponibles con demanda activa.", act)
        elif cov_days is not None and cov_days < horizon_days:
            act = "Dar seguimiento" if (suggested_qty == 0 and incoming_qty > 0) else "Pedir"
            ind_disp = _sem(
                "rojo",
                "Se agota antes de llegada",
                f"Cobertura {cov_months:.1f} meses menor a {horizon_days / days_per_month:.1f} meses de llegada.",
                act,
            )
        elif is_top and cov_days is not None and cov_days < top_alert_cov_days:
            act = "Dar seguimiento" if (suggested_qty == 0 and incoming_qty > 0) else "Pedir"
            ind_disp = _sem(
                "rojo",
                f"Cobertura TOP < {top_alert_cov_days}d",
                f"Producto TOP con cobertura de {cov_months:.1f} meses (< {top_alert_cov_days} días).",
                act,
            )
        elif cov_days is not None and cov_days < (horizon_days + avail_amber):
            ind_disp = _sem(
                "ámbar",
                "Margen ajustado",
                f"Menos de {avail_amber} días de margen hasta próxima llegada ({cov_months:.1f} meses).",
            )
        else:
            ind_disp = _sem("verde", "Sano", "Alcanza hasta la próxima llegada con margen suficiente.")

    # 2. Exceso
    total_phys = float(repl_info.get("total_physical_sellable") or 0.0)
    u12 = float(sales_info.get("units_12m_clean") or 0.0)
    if missing_req:
        ind_exc = _sem("gris", "Sin datos", "Faltan datos para calcular exceso.")
    elif ccat in NO_EXHIBITION_CATEGORIES:
        ind_exc = _sem("verde", "No aplica", f"Categoría {ccat} fuera de medición de exceso comercial.")
    elif total_phys > 0 and u12 <= 0 and ccat != "NEW" and status not in ("Candidato", "Prueba"):
        ind_exc = _sem("rojo", "Sin venta en 12 meses", f"{int(round(total_phys))} pzas sin venta en 12 meses.", "Enviar a liberación")
    elif cov_days is not None and cov_days > excess_red_days:
        ind_exc = _sem(
            "rojo",
            "Exceso crítico",
            f"Cobertura de {cov_months:.1f} meses (mayor a {excess_red_days / days_per_month:.1f} meses).",
            "Enviar a liberación",
        )
    elif cov_days is not None and cov_days > overstock_days:
        ind_exc = _sem(
            "ámbar",
            "Sobrestock",
            f"Cobertura de {cov_months:.1f} meses ({overstock_days / days_per_month:.1f} a {excess_red_days / days_per_month:.1f} meses).",
        )
    else:
        ind_exc = _sem("verde", "Sano", "Cobertura dentro del rango objetivo.")

    # 3. Días en piso sin venta
    dns = exh_state["max_days_no_sale_by_product"].get(pid, 0)
    if ccat in NO_EXHIBITION_CATEGORIES:
        ind_dns = _sem("verde", "No aplica", f"Categoría {ccat} sin exhibición.")
    elif dns >= rez_cand_days:
        ind_dns = _sem("rojo", f"{dns} días sin venta", f"Acumula {dns} días en piso sin venta.", "Mover de tienda o pasar a rezagado")
    elif dns >= floor_amber_days:
        ind_dns = _sem("ámbar", f"{dns} días sin venta", f"Entre {floor_amber_days} y {rez_cand_days - 1} días en piso sin venta.")
    else:
        ind_dns = _sem("verde", "Sano", f"{dns} días sin venta en piso.")

    # 4. Exhibición
    st_map = exh_state["store_status_by_product"].get(pid, {})
    mandatory_stores = [s for s in st_map.values() if s["obligation"] == "obligatoria"]
    allowed_stores = [s for s in st_map.values() if s["allowed"]]
    on_floor_any = any(s["state"] == "En piso" for s in st_map.values())
    missing_mandatory = [s for s in mandatory_stores if s["state"] != "En piso"]
    no_space_mandatory = [s for s in mandatory_stores if s["state"] == "Sin espacio"]

    if ccat in NO_EXHIBITION_CATEGORIES:
        ind_exh = _sem("verde", "No aplica", f"Categoría {ccat} fuera de exhibición.")
    elif not allowed_stores and status in ("Sin definir", "Candidato"):
        ind_exh = _sem("gris", "Sin definir", "Sin tiendas permitidas configuradas.")
    elif total_phys > 0 and allowed_stores and not on_floor_any:
        ind_exh = _sem("rojo", "No exhibido", "Tiene existencia pero no está en piso en ninguna tienda permitida.", "Exhibir")
    elif missing_mandatory:
        names = ", ".join(s["store_name"] for s in missing_mandatory)
        ind_exh = _sem("ámbar", "Falta en tienda obligatoria", f"Falta en piso en: {names}.")
    else:
        ind_exh = _sem("verde", "Exhibido completo", "Exhibido en todas las tiendas obligatorias.")

    # 5. Margen en Exhibición Maestra / TOP
    curr_margin = float(disc_info.get("current_margin_supplier_pct") or 0.0)
    if status != "Maestra" and ccat not in ("EXMAE", "TOP"):
        ind_mgn = _sem("verde", "No aplica", f"Piso de margen aplica a EXMAE/TOP (margen actual {curr_margin:.1f}%).")
    elif float(product.get("cost") or 0.0) <= 0:
        ind_mgn = _sem("gris", "Sin costo", "Falta costo de proveedor.")
    elif float(product.get("list_price") or 0.0) <= 0:
        ind_mgn = _sem("gris", "Sin precio de lista", "Falta precio de lista para calcular margen.")
    elif curr_margin < margin_floor_pct:
        ind_mgn = _sem("rojo", f"Margen {curr_margin:.1f}%", f"Debajo del piso de {margin_floor_pct:.0f}% en Maestra.", "Revisar precio o descuento")
    elif curr_margin < margin_green_pct:
        ind_mgn = _sem("ámbar", f"Margen {curr_margin:.1f}%", f"Entre {margin_floor_pct:.0f}% y {margin_green_pct:.0f}% sobre costo proveedor.")
    else:
        ind_mgn = _sem("verde", f"Margen {curr_margin:.1f}%", "Margen saludable sobre costo proveedor.")

    # 6. Presupuesto de categoría
    if budget_cat_info:
        used_pct = float(budget_cat_info.get("used_pct") or 0.0)
        avail_b = float(budget_cat_info.get("available") or 0.0)
        rem_b = float(
            budget_cat_info["remaining_after_order"]
            if budget_cat_info.get("remaining_after_order") is not None
            else avail_b
        )
        if avail_b < 0 or rem_b < 0 or used_pct > 100.0:
            ind_bud = _sem("rojo", "Excedido", f"Presupuesto de {cat} excedido ({used_pct:.0f}% usado).", "Ver lista de liberación")
        elif used_pct >= budget_amber_pct:
            ind_bud = _sem("ámbar", f"{used_pct:.0f}% usado", f"Presupuesto de {cat} entre {budget_amber_pct:.0f}% y 100%.")
        else:
            ind_bud = _sem("verde", f"{used_pct:.0f}% usado", f"Presupuesto de {cat} disponible.")
    else:
        ind_bud = _sem("gris", "Sin datos", "Sin cálculo de presupuesto.")

    # 7. Producto en prueba
    te = exh_state["trial_eval_by_product"].get(pid)
    if te:
        if te["ratio_pct"] >= trial_pass_pct:
            ind_tri = _sem("verde", f"Prueba {te['ratio_pct']:.0f}%", te["recommendation"])
        elif te["at_close"] and te["ratio_pct"] < trial_amber_pct:
            ind_tri = _sem("rojo", f"Prueba {te['ratio_pct']:.0f}%", te["recommendation"], "Extender o sacar")
        else:
            ind_tri = _sem("ámbar", f"Prueba {te['ratio_pct']:.0f}%", te["recommendation"])
    else:
        ind_tri = _sem("verde", "No aplica", "Producto fuera de estatus Prueba.")

    # 8. Orden con proveedor
    has_overdue_90 = bool(repl_info.get("has_overdue_po_90d", False))
    has_overdue = bool(repl_info.get("has_overdue_po", False))
    if has_overdue_90:
        ind_po = _sem(
            "rojo",
            "Orden vencida más de 90 días",
            f"Orden vencida hace más de {int(params('exclude_po_overdue_days'))} días (excluida del inventario por llegar).",
            "Cancelar orden",
        )
    elif has_overdue:
        ind_po = _sem("rojo", "Orden atrasada", "Fecha compromiso vencida con proveedor.", "Dar seguimiento")
    elif incoming_qty > 0 and ind_disp["color"] == "ámbar":
        ind_po = _sem("ámbar", "Cobertura baja en tránsito", "Orden en fecha pero cobertura ajustada.")
    else:
        ind_po = _sem("verde", "En tiempo", "Sin atrasos en órdenes abiertas.")

    # 9. Reparaciones
    rep_qty = exh_state["repair_qty_by_product"].get(pid, 0.0)
    rep_days = exh_state["repair_days_by_product"].get(pid, 0)
    if rep_qty > 0 and rep_days > repair_red_days:
        ind_rep = _sem("rojo", f"Reparación {rep_days}d", f"{int(round(rep_qty))} pza(s) con más de {repair_red_days} días en reparación.", "Resolver o rematar")
    elif rep_qty > 0 and rep_days >= repair_amber_days:
        ind_rep = _sem("ámbar", f"Reparación {rep_days}d", f"{int(round(rep_qty))} pza(s) entre {repair_amber_days} y {repair_red_days} días.")
    else:
        ind_rep = _sem("verde", "Sano", "Sin piezas detenidas en reparación.")

    # 10. Días en almacén sin exhibirse (Complemento 11 dic Sec. 2)
    unexh_info = exh_state.get("unexhibited_by_product", {}).get(pid, {})
    d_unexh = unexh_info.get("days_without_display")
    u_col = unexh_info.get("unexhibited_color", "gris")
    u_act = unexh_info.get("unexhibited_action", "Ninguna")
    u_var = unexh_info.get("unexhibited_variant")
    if d_unexh is None:
        ind_unexh = _sem("gris", "No aplica", "Sin contador de almacén sin exhibir.")
    elif d_unexh == 0 and not unexh_info.get("applies"):
        ind_unexh = _sem("verde", "En piso", "Exhibido en piso.")
    else:
        lbl_u = f"{d_unexh} días ({u_var})" if u_var else f"{d_unexh} días sin exhibirse"
        det_u = f"{unexh_info.get('unexhibited_qty', 0)} pzas sin exhibirse ({u_var or 'almacén'})."
        ind_unexh = _sem(u_col, lbl_u, det_u, u_act if u_col == "rojo" else None)
        if u_col == "ámbar":
            ind_unexh["action"] = u_act

    indicators = {
        "disponibilidad": ind_disp,
        "exceso": ind_exc,
        "dias_sin_venta": ind_dns,
        "exhibicion": ind_exh,
        "margen_maestra": ind_mgn,
        "presupuesto": ind_bud,
        "prueba": ind_tri,
        "orden_proveedor": ind_po,
        "reparaciones": ind_rep,
    }

    # Semáforo general del producto (el más grave entre los propios del producto + sin exhibirse; no cuenta presupuesto)
    own_keys = [
        "disponibilidad", "exceso", "dias_sin_venta", "exhibicion",
        "margen_maestra", "prueba", "orden_proveedor", "reparaciones",
    ]
    own_inds = [indicators[k] for k in own_keys]
    if unexh_info.get("applies"):
        own_inds.append(ind_unexh)
    worst_ind = max(own_inds, key=lambda x: SEMAPHORE_SEVERITY[x["color"]])
    overall = dict(worst_ind)

    # Lista de alertas (PM Sec. 9.7 + Sec. 16 + D2 + DOC 4 Sec. 5.7)
    alerts: List[Dict[str, Any]] = []

    def _add_alert(name: str, severity: str, detail: str, actions: Optional[List[str]] = None) -> None:
        alerts.append({"name": name, "severity": severity, "detail": detail, "actions": actions or []})

    if is_top and avail_today <= 0 and (not missing_req or product.get("is_top_manual") == 1 or ccat == "TOP"):
        _add_alert("Top en quiebre", "rojo", "Producto Top sin existencia disponible.", ["Pedir"])
    elif ind_disp["color"] == "rojo" or (
        is_top and not missing_req and cov_days is not None and cov_days < max(avail_amber, top_alert_cov_days)
    ):
        _add_alert("Quiebre próximo", "rojo", ind_disp["detail"], [ind_disp["action"] or "Pedir"])

    has_descon_open_po = bool(
        ccat == "DESCON" and (incoming_qty > 0 or bool(repl_info.get("open_orders")) or repl_info.get("has_open_po_in_descon"))
    )
    added_pause_po_alert = False
    if (
        not missing_req
        and ccat not in NO_EXHIBITION_CATEGORIES
        and (
            (cov_days is not None and cov_days > overstock_days)
            or (total_phys > 0 and u12 <= 0 and ccat != "NEW" and status not in ("Candidato", "Prueba", "Sin definir"))
        )
    ):
        _add_alert("Sobrestock", "rojo" if ind_exc["color"] == "rojo" else "ámbar", ind_exc["detail"], ["Enviar a liberación"])
        if incoming_qty > 0:
            _add_alert(
                "Pausar o cancelar orden abierta",
                "rojo",
                f"Tiene sobrestock y además {int(round(incoming_qty))} pzas por llegar.",
                ["Cancelar orden"],
            )
            added_pause_po_alert = True

    if has_descon_open_po and not added_pause_po_alert:
        _add_alert(
            "Pausar o cancelar orden abierta",
            "rojo",
            f"Producto en categoría DESCON con orden de compra abierta ({int(round(incoming_qty))} pzas por llegar).",
            ["Cancelar orden"],
        )

    if dns >= baja_days:
        _add_alert("Sugerencia de baja", "rojo", f"{dns} días en piso sin venta (≥{baja_days}).", ["Mover de tienda o pasar a rezagado"])
    elif dns >= rez_cand_days:
        _add_alert("Candidato a rezagado", "rojo", f"{dns} días en piso sin venta (≥{rez_cand_days}).", ["Mover de tienda o pasar a rezagado"])

    if ind_exh["color"] == "rojo":
        _add_alert("No exhibido", "rojo", ind_exh["detail"], ["Exhibir"])
    if no_space_mandatory:
        names = ", ".join(s["store_name"] for s in no_space_mandatory)
        _add_alert("Maestra sin espacio en tienda", "ámbar", f"Exhibición obligatoria sin espacio en: {names}.")

    first_exh_dt = parse_date(product.get("first_exhibition_date"))
    if first_exh_dt and (as_of - first_exh_dt).days < new_days:
        _add_alert("Nuevo", "verde", f"Menos de {new_days} días desde primera exhibición.")

    if (
        u12 <= 0
        and sales_info.get("stockout_days_6m", 0) >= 30
        and total_phys <= 0
        and status not in ("Bajo pedido", "Baja", "Candidato", "Sin definir")
    ):
        _add_alert("Sin venta por falta de existencia", "ámbar", "Sin venta debido a falta de inventario.")
    elif not missing_req and total_phys > 0 and sales_info.get("units_6m_clean", 0.0) <= 0 and status not in ("Candidato", "Prueba", "Sin definir"):
        _add_alert("Con existencia y sin venta", "ámbar", f"{int(round(total_phys))} pzas disponibles sin venta en 6 meses.")

    if repl_info.get("is_set_incomplete"):
        _add_alert("Set incompleto", "ámbar", repl_info.get("set_incomplete_detail") or "Piezas desbalanceadas en set/modular.")

    if ind_mgn["color"] == "rojo":
        _add_alert("Margen bajo el piso", "rojo", ind_mgn["detail"], ["Revisar precio o descuento"])

    if has_overdue_90:
        _add_alert(
            "Orden vencida más de 90 días",
            "rojo",
            ind_po["detail"],
            ["Cancelar orden", "Exigir fecha al proveedor"],
        )
    elif has_overdue:
        _add_alert("Orden atrasada", "rojo", ind_po["detail"], ["Dar seguimiento", "Exigir fecha al proveedor"])

    if sales_info.get("unclassified_peaks_count", 0) > 0:
        _add_alert("Pico por clasificar", "ámbar", f"{sales_info['unclassified_peaks_count']} pico(s) pendiente(s) de clasificación comercial.")

    if ind_rep["color"] == "rojo":
        _add_alert("Más de 30 días en reparación", "rojo", ind_rep["detail"], ["Resolver o rematar"])

    if sales_info.get("is_top_vaca"):
        _add_alert(
            "Top es Vaca",
            "ámbar",
            "Producto Top con margen por debajo de la mediana de su subcategoría: negociar costo o revisar precio.",
            ["Revisar precio o descuento"],
        )

    if sales_info.get("performance_label_changed"):
        prev_lbl = product.get("previous_performance_label") or "Sin clasificar"
        curr_lbl = sales_info.get("performance_label") or "Sin clasificar"
        _add_alert(
            "Cambio de etiqueta",
            "ámbar",
            f"Etiqueta de desempeño cambió de {prev_lbl} a {curr_lbl}.",
        )

    if missing_req:
        _add_alert("Sin datos", "gris", f"Faltan datos obligatorios: {', '.join(missing_req)}.")

    if not has_photos.get("product"):
        _add_alert("Sin foto", "gris", "Falta foto del producto en el repositorio.")

    return {
        "overall": overall,
        "indicators": indicators,
        "unexhibited_semaphore": ind_unexh,
        "alerts": alerts,
        "alert_names": [a["name"] for a in alerts],
    }
