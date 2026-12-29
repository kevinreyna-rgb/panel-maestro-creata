"""Importador 100% SOLO LECTURA de Kárdex histórico (ej. Kárdex 2024) para antigüedad en exhibición.

Reglas de diseño:
- Lee archivos `.xlsx` o `.csv` en modo estrictamente solo lectura (nunca copia ni modifica el archivo fuente).
- NO expande movimientos a `daily_snapshots` (evita explosión de filas y borrado en `live_sync`).
- Inserta eventos idempotentes (`entrada_piso` / `salida_piso`) en `floor_display_events` con `source='kardex_2024'`
  y `event_key` único.
- Precalcula y guarda `floor_tenure` por `(product_id, store_id)` respetando reingresos sin inflar antigüedad.
- Conserva `products.first_exhibition_date` intacto si ya existe una fecha anterior; solo lo rellena si era NULL o posterior.
"""

from __future__ import annotations

import csv
import hashlib
import re
import sqlite3
import unicodedata
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from db import get_connection, init_db, now_iso, rows_to_dicts, today_iso
from engines import parse_date
from engines.exhibition_engine import DEFAULT_BRIEF_EXIT_GRACE_DAYS, compute_floor_tenure_intervals

ALLOWED_KARDEX_READONLY: bool = True

STORE_NAME_TO_CODE: Dict[str, str] = {
    "CREATA PUERTO CANCUN": "PC",
    "PUERTO CANCUN": "PC",
    "PTC": "PC",
    "PC": "PC",
    "CREATA LIVING COLOSIO": "COL",
    "LIVING COLOSIO": "COL",
    "COLOSIO": "COL",
    "COL": "COL",
    "CREATA LIVING PLAYA": "PLA",
    "LIVING PLAYA": "PLA",
    "PLAYA DEL CARMEN": "PLA",
    "PLAYA": "PLA",
    "PLA": "PLA",
    "PDC": "PLA",
    "PL": "PLA",
    "CASA CREATA BONAMPAK": "CC",
    "CASA CREATA": "CC",
    "BONAMPAK": "CC",
    "CCB": "CC",
    "CC": "CC",
}

ENTRY_TOKENS = ("ENTRADA", "INGRESO", "TRASPASO ENTRADA", "TRASLADO ENTRADA", "ALTA PISO", "EXHIBICION", "EXHIBIR", "IN")
EXIT_TOKENS = ("SALIDA", "VENTA", "EGRESO", "TRASPASO SALIDA", "TRASLADO SALIDA", "RETIRO", "BAJA PISO", "DEVOLUCION", "OUT")
_ENTRY_TOKENS_RE = re.compile(r"\b(?:" + "|".join(re.escape(tok) for tok in ENTRY_TOKENS) + r")\b")
_EXIT_TOKENS_RE = re.compile(r"\b(?:" + "|".join(re.escape(tok) for tok in EXIT_TOKENS) + r")\b")


def _norm(text: Any) -> str:
    s = " ".join(str(text or "").strip().split())
    if not s:
        return ""
    decomp = unicodedata.normalize("NFD", s)
    clean = "".join(ch for ch in decomp if unicodedata.category(ch) != "Mn")
    return clean.upper()


def _parse_any_date(val: Any) -> Optional[str]:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.date().isoformat()
    if isinstance(val, date):
        return val.isoformat()
    raw = str(val).strip()
    if not raw:
        return None
    # ISO YYYY-MM-DD
    m_iso = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})", raw)
    if m_iso:
        try:
            return date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))).isoformat()
        except ValueError:
            return None
    # MX DD/MM/YYYY
    m_mx = re.match(r"^(\d{1,2})[-/](\d{1,2})[-/](\d{2,4})", raw)
    if m_mx:
        y = int(m_mx.group(3))
        if y < 100:
            y += 2000
        try:
            return date(y, int(m_mx.group(2)), int(m_mx.group(1))).isoformat()
        except ValueError:
            return None
    dt = parse_date(raw)
    return dt.isoformat() if dt else None


def _to_float(val: Any) -> float:
    if val is None:
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    cleaned = str(val).strip().replace(",", "").replace("$", "")
    if not cleaned:
        return 0.0
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def _detect_columns(headers: List[str]) -> Dict[str, Optional[int]]:
    norm_h = [_norm(h) for h in headers]

    def find_first(candidates: Tuple[str, ...]) -> Optional[int]:
        for cand in candidates:
            for idx, h in enumerate(norm_h):
                if h == cand or cand in h:
                    return idx
        return None

    return {
        "sku": find_first(("CLAVE", "SKU", "CODIGO", "ARTICULO")),
        "store": find_first(("SUCURSAL", "TIENDA", "ALMACEN", "UBICACION", "BODEGA")),
        "date": find_first(("FECHA", "DATE", "DIA")),
        "mov_type": find_first(("TIPO", "MOVIMIENTO", "CONCEPTO", "OPERACION", "EVENTO")),
        "qty": find_first(("CANTIDAD", "QTY", "PIEZAS", "UNIDADES", "ENTRADA", "MOV")),
        "qty_after": find_first(("EXISTENCIA FINAL", "SALDO", "EXISTENCIA", "QTY_AFTER", "FINAL")),
        "folio": find_first(("FOLIO", "DOCUMENTO", "REFERENCIA", "ID")),
    }


def _iter_source_rows(file_path: Path) -> Tuple[List[str], List[List[Any]]]:
    suffix = file_path.suffix.lower()
    if suffix == ".csv":
        with file_path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = list(csv.reader(fh))
        if not reader:
            return [], []
        return [str(c) for c in reader[0]], reader[1:]
    if suffix in (".xlsx", ".xlsm"):
        import openpyxl

        wb = openpyxl.load_workbook(filename=str(file_path), read_only=True, data_only=True)
        try:
            ws = wb.active
            rows_iter = ws.iter_rows(values_only=True)
            headers: List[str] = []
            data_rows: List[List[Any]] = []
            for row in rows_iter:
                vals = list(row)
                if not headers:
                    if any(v is not None and str(v).strip() for v in vals):
                        headers = [str(v or "").strip() for v in vals]
                    continue
                if any(v is not None and str(v).strip() for v in vals):
                    data_rows.append(vals)
            return headers, data_rows
        finally:
            wb.close()
    raise ValueError(f"Formato no soportado para kárdex: {suffix} (usa .xlsx o .csv)")


def _classify_event_type(mov_raw: str, qty: float, qty_after: Optional[float]) -> Optional[str]:
    mt = _norm(mov_raw)
    if _EXIT_TOKENS_RE.search(mt):
        if qty_after is not None and qty_after > 0:
            return None  # Salió 1 pieza pero siguen quedando piezas en piso
        return "salida_piso"
    if _ENTRY_TOKENS_RE.search(mt):
        return "entrada_piso"
    if qty_after is not None:
        return "entrada_piso" if qty_after > 0 else "salida_piso"
    if qty > 0:
        return "entrada_piso"
    if qty < 0:
        return "salida_piso"
    return None


def import_kardex_file(
    conn: sqlite3.Connection,
    file_path: str | Path,
    *,
    source_tag: str = "kardex_2024",
    brief_exit_grace_days: int = DEFAULT_BRIEF_EXIT_GRACE_DAYS,
    dry_run: bool = False,
    as_of: Optional[date] = None,
) -> Dict[str, Any]:
    """Importa un archivo de Kárdex (solo lectura) en `floor_display_events` y precalcula `floor_tenure`."""
    if not ALLOWED_KARDEX_READONLY:
        raise PermissionError("El importador de kárdex opera estrictamente en solo lectura.")
    src = Path(file_path)
    if not src.is_file():
        raise FileNotFoundError(f"No se encontró el archivo de kárdex: {src}")

    headers, raw_rows = _iter_source_rows(src)
    col_map = _detect_columns(headers)
    if col_map["sku"] is None or col_map["store"] is None or col_map["date"] is None:
        raise ValueError(
            "El archivo de kárdex debe contener columnas identificables de Clave/SKU, Sucursal/Tienda y Fecha."
        )

    sku_to_prod = {
        str(r["sku"]).strip().upper(): dict(r)
        for r in conn.execute("SELECT id, sku, first_exhibition_date FROM products WHERE archived = 0").fetchall()
    }
    store_code_to_id = {
        str(r["code"]).strip().upper(): int(r["id"])
        for r in conn.execute("SELECT id, code FROM stores").fetchall()
    }

    parsed_events: List[Dict[str, Any]] = []
    unmatched_skus: set[str] = set()
    unmatched_stores: set[str] = set()
    skipped_rows = 0

    for row_idx, row in enumerate(raw_rows, start=2):
        def cell(key: str) -> Any:
            idx = col_map[key]
            return row[idx] if idx is not None and idx < len(row) else None

        sku = _norm(cell("sku"))
        if not sku:
            skipped_rows += 1
            continue
        prod = sku_to_prod.get(sku)
        if not prod:
            unmatched_skus.add(sku)
            continue

        store_raw = _norm(cell("store"))
        store_code = STORE_NAME_TO_CODE.get(store_raw)
        if not store_code:
            for k_name, code in STORE_NAME_TO_CODE.items():
                if k_name in store_raw:
                    store_code = code
                    break
        store_id = store_code_to_id.get(store_code or "")
        if not store_id:
            unmatched_stores.add(store_raw or "(vacío)")
            continue

        ev_date = _parse_any_date(cell("date"))
        if not ev_date:
            skipped_rows += 1
            continue

        qty = _to_float(cell("qty"))
        qty_after_raw = cell("qty_after")
        qty_after = _to_float(qty_after_raw) if qty_after_raw is not None and str(qty_after_raw).strip() != "" else None
        mov_raw = str(cell("mov_type") or "").strip()
        ev_type = _classify_event_type(mov_raw, qty, qty_after)
        if not ev_type:
            skipped_rows += 1
            continue

        folio = str(cell("folio") or f"row{row_idx}").strip()
        key_seed = f"{source_tag}|{prod['id']}|{store_id}|{ev_type}|{ev_date}|{folio}"
        ev_key = hashlib.sha1(key_seed.encode("utf-8")).hexdigest()

        parsed_events.append(
            {
                "product_id": int(prod["id"]),
                "store_id": int(store_id),
                "event_type": ev_type,
                "event_date": ev_date,
                "qty_after": float(qty_after if qty_after is not None else (max(1.0, qty) if ev_type == "entrada_piso" else 0.0)),
                "notes": f"{mov_raw} ({folio})".strip(),
                "source": source_tag,
                "event_key": ev_key,
            }
        )

    inserted = 0
    duplicates = 0
    tenure_updated = 0
    first_exh_updated = 0
    now = now_iso()
    ref_date = as_of or date.fromisoformat(today_iso())

    if not dry_run:
        for ev in parsed_events:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO floor_display_events (
                    product_id, store_id, event_type, event_date, qty_after, notes, source, created_at, event_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ev["product_id"],
                    ev["store_id"],
                    ev["event_type"],
                    ev["event_date"],
                    ev["qty_after"],
                    ev["notes"],
                    ev["source"],
                    now,
                    ev["event_key"],
                ),
            )
            if cur.rowcount > 0:
                inserted += 1
            else:
                duplicates += 1

        affected_pairs = sorted({(ev["product_id"], ev["store_id"]) for ev in parsed_events})
        # Verificar existencia actual en piso para cada par
        floor_now: set[Tuple[int, int]] = set()
        for r in conn.execute(
            """
            SELECT ib.product_id, l.store_id
            FROM inventory_balances ib
            JOIN locations l ON l.id = ib.location_id
            WHERE l.location_type = 'store_floor' AND ib.qty_physical > 0 AND l.store_id IS NOT NULL
            """
        ).fetchall():
            floor_now.add((int(r[0]), int(r[1])))

        earliest_by_prod: Dict[int, str] = {}
        for pid, sid in affected_pairs:
            evs = rows_to_dicts(
                conn.execute(
                    """
                    SELECT event_type, event_date, qty_after
                    FROM floor_display_events
                    WHERE product_id = ? AND store_id = ?
                    ORDER BY event_date ASC, id ASC
                    """,
                    (pid, sid),
                ).fetchall()
            )
            tenure = compute_floor_tenure_intervals(
                evs,
                ref_date,
                on_floor_today=(pid, sid) in floor_now,
                brief_exit_grace_days=brief_exit_grace_days,
            )
            conn.execute(
                """
                INSERT INTO floor_tenure (
                    product_id, store_id, first_exhibition_date, current_streak_start_date,
                    accumulated_floor_days, last_exit_date, reentry_count, source, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(product_id, store_id) DO UPDATE SET
                    first_exhibition_date = excluded.first_exhibition_date,
                    current_streak_start_date = excluded.current_streak_start_date,
                    accumulated_floor_days = excluded.accumulated_floor_days,
                    last_exit_date = excluded.last_exit_date,
                    reentry_count = excluded.reentry_count,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (
                    pid,
                    sid,
                    tenure["first_exhibition_date"],
                    tenure["current_streak_start_date"],
                    tenure["accumulated_floor_days"],
                    tenure["last_exit_date"],
                    tenure["reentry_count"],
                    source_tag,
                    now,
                ),
            )
            tenure_updated += 1
            if tenure["first_exhibition_date"]:
                prev = earliest_by_prod.get(pid)
                if prev is None or tenure["first_exhibition_date"] < prev:
                    earliest_by_prod[pid] = tenure["first_exhibition_date"]

        for pid, earliest_dt in earliest_by_prod.items():
            cur_p = conn.execute("SELECT first_exhibition_date FROM products WHERE id = ?", (pid,)).fetchone()
            existing_dt = cur_p["first_exhibition_date"] if cur_p else None
            if not existing_dt or earliest_dt < existing_dt:
                conn.execute("UPDATE products SET first_exhibition_date = ? WHERE id = ?", (earliest_dt, pid))
                first_exh_updated += 1

        conn.commit()

    return {
        "ok": True,
        "dry_run": dry_run,
        "source_file": str(src),
        "source_tag": source_tag,
        "rows_read": len(raw_rows),
        "events_parsed": len(parsed_events),
        "events_inserted": inserted,
        "events_skipped_duplicate": duplicates,
        "tenure_rows_updated": tenure_updated,
        "first_exhibition_backfilled": first_exh_updated,
        "skipped_rows": skipped_rows,
        "unmatched_skus_count": len(unmatched_skus),
        "unmatched_stores": sorted(unmatched_stores),
    }


def import_kardex_to_db(
    db_path: str | Path,
    file_path: str | Path,
    *,
    source_tag: str = "kardex_2024",
    brief_exit_grace_days: int = DEFAULT_BRIEF_EXIT_GRACE_DAYS,
    dry_run: bool = False,
) -> Dict[str, Any]:
    init_db(db_path)
    conn = get_connection(db_path, reuse=False)
    try:
        return import_kardex_file(
            conn,
            file_path,
            source_tag=source_tag,
            brief_exit_grace_days=brief_exit_grace_days,
            dry_run=dry_run,
        )
    finally:
        conn.close()
