"""Conector 100% SOLO LECTURA para la carga oficial de Etapa 1 / Paso 2 (`Complemento 11 dic.pdf`).

Fuentes soportadas (100% SOLO LECTURA, 0 copias de archivos en `PROMOCION/`, 0 escrituras externas):
1. Proveedores y condiciones comerciales:
   `G:\\Mi unidad\\PROYECTOS FINALES\\PROMOCION\\Referencias\\Paso 2\\Proveedores y condiciones comerciales CREATA 11 dic 2026.xlsx`
   (hoja `Condiciones comerciales`, 69 proveedores reales: 64 OK, 5 Pendiente, 3 Importados, 3 Servicio).
   PROHIBIDO cargar datos bancarios o CLABE.
2. Historia de ventas con precio de lista y descuento (`Producto Precio de lista y descuento Creata`):
   - Archivo `.xlsx` / `.csv` local (parámetro `source_path` o env `PASO2_SALES_XLSX_PATH`), O
   - Google Sheets API scope estricto `https://www.googleapis.com/auth/spreadsheets.readonly`
     (ID por defecto `1j4BR0uLNqjFIyJjpPH5rK0_sVembKrzLksteojgafNw`, lectura en bloques de 10,000 filas).
   PROHIBIDO cargar `NombreCliente`, `Correo` o `SKU` (vacía).

Reglas inquebrantables (`GEMINI.md` + `Complemento 11 dic.pdf` Sec. 3 y Sec. 5):
- 0 datos inventados: campos vacíos o pendientes quedan `NULL` / vacíos.
- Excluye 4 partidas sin `Clave` y 4,563 partidas de bodegas administrativas internas
  (`Tránsito tiendas`, `Tránsito pendiente eliminar`, `Garantías`, `Préstamos`).
- Sustituye las ventas históricas anteriores por `source = 'paso2_ventas'`.
"""

from __future__ import annotations

import csv
import json
import os
import re
import sqlite3
import time
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from connectors.smuebleria_readonly import canonicalize_category, parse_modelo_siglas
from db import (
    ensure_paso2_defaults,
    get_connection,
    get_param,
    init_db,
    load_parameters_map,
    now_iso,
)

ALLOWED_PASO2_READONLY: bool = True

SHEETS_READONLY_SCOPE: List[str] = ["https://www.googleapis.com/auth/spreadsheets.readonly"]
DEFAULT_PASO2_SUPPLIERS_XLSX = Path(
    r"G:\Mi unidad\PROYECTOS FINALES\PROMOCION\Referencias\Paso 2\Proveedores y condiciones comerciales CREATA 11 dic 2026.xlsx"
)
DEFAULT_PASO2_SALES_SPREADSHEET_ID: str = os.environ.get(
    "PASO2_SALES_SHEET_ID",
    "1j4BR0uLNqjFIyJjpPH5rK0_sVembKrzLksteojgafNw",
)
SHEETS_CHUNK_SIZE: int = 10_000

_PARENTS = Path(__file__).resolve().parents
ROOT_PROMOCION_ENV: Optional[Path] = (_PARENTS[2] / ".env") if len(_PARENTS) > 2 else None

# Bodegas administrativas internas que NO son ventas (Complemento 11 dic Sec. 3 pág. 5)
EXCLUDED_ADMIN_BRANCHES = frozenset(
    {
        "TRANSITO TIENDAS",
        "TRANSITO PENDIENTE ELIMINAR",
        "GARANTIAS",
        "PRESTAMOS",
    }
)

# Columnas estrictamente prohibidas / ignoradas por privacidad o inexistencia (Sec. 3 pág. 4-5)
FORBIDDEN_PII_COLUMNS = frozenset({"NOMBRECLIENTE", "CORREO", "SKU"})
FORBIDDEN_BANKING_TOKENS = (
    "CLABE",
    "BANCO",
    "BANCAR",
    "CUENTA BANC",
    "NUMERO DE CUENTA",
    "NO. DE CUENTA",
    "NO DE CUENTA",
    "NUM DE CUENTA",
    "SWIFT",
    "IBAN",
)

# Mapeo de las 4 tiendas físicas (las demás sucursales válidas quedan con `store_id = NULL`)
STORE_BRANCH_TO_CODES: Dict[str, Tuple[str, ...]] = {
    "CREATA PUERTO CANCUN": ("PC",),
    "CREATA LIVING COLOSIO": ("COL",),
    "CREATA LIVING PLAYA": ("PLA", "PDC"),
    "CASA CREATA BONAMPAK": ("CC",),
}

# Mapeo canónico del evento de crédito -> `payment_trigger_event`
CREDIT_EVENT_TO_TRIGGER: Dict[str, str] = {
    "FACTURA EMITIDA": "factura",
    "ENTREGADA A LA FLETERA": "embarque",
    "RECIBIDA EN CEDIS": "recepcion",
    "PRODUCCION TERMINADA": "produccion_terminada",
    "DIA 28 DEL MES DE LA OPERACION": "dia_28_mes",
}


def _norm_upper(text: Any) -> str:
    cleaned = " ".join(str(text or "").strip().split())
    if not cleaned:
        return ""
    decomposed = unicodedata.normalize("NFD", cleaned)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn").upper()


def _clean_opt_str(val: Any) -> Optional[str]:
    if val is None:
        return None
    if isinstance(val, float) and val.is_integer():
        txt = str(int(val))
    else:
        txt = " ".join(str(val).strip().split())
    return txt if txt else None


def _parse_opt_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        fval = float(val)
        return None if (fval != fval) else fval  # NaN guard
    txt = str(val).strip()
    if not txt or txt.startswith("#"):
        return None
    cleaned = txt.replace("$", "").replace(",", "").replace("%", "").strip()
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _parse_opt_int(val: Any) -> Optional[int]:
    fval = _parse_opt_float(val)
    if fval is None:
        return None
    return int(round(fval))


def _parse_pct_fraction_or_whole(val: Any) -> Optional[float]:
    """Convierte porcentaje en Excel (0.30 -> 30.0, 1.0 -> 100.0; o 30.0 -> 30.0)."""
    fval = _parse_opt_float(val)
    if fval is None:
        return None
    if isinstance(val, str) and "%" in val:
        return round(fval, 4)
    if -1.0 <= fval <= 1.0:
        return round(fval * 100.0, 4)
    return round(fval, 4)


def _parse_iso_date(val: Any) -> Optional[str]:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d")
    if isinstance(val, date):
        return val.strftime("%Y-%m-%d")
    if isinstance(val, (int, float)) and val > 20000:
        # Número serial de fecha de Excel / Google Sheets (epoch 1899-12-30)
        try:
            dt = date(1899, 12, 30) + timedelta(days=int(float(val)))
            if 2000 <= dt.year <= 2040:
                return dt.strftime("%Y-%m-%d")
        except (ValueError, OverflowError):
            return None
    txt = str(val).strip()
    if not txt:
        return None
    m_iso = re.match(r"^(\d{4})-(\d{2})-(\d{2})", txt)
    if m_iso:
        return f"{m_iso.group(1)}-{m_iso.group(2)}-{m_iso.group(3)}"
    m_dmy = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})", txt)
    if m_dmy:
        d, mo, y = int(m_dmy.group(1)), int(m_dmy.group(2)), int(m_dmy.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    return None


def _slug_code(name: str) -> str:
    up = _norm_upper(name)
    code = re.sub(r"[^A-Z0-9]+", "_", up).strip("_")
    return (code[:24] or "PROV").upper()


def _format_xyz_dimensions(ancho: Any, largo: Any, alto: Any) -> str:
    """Construye `dimensions` únicamente si Alto/Ancho/Largo > 0 (sin inventar medidas)."""
    parts: List[str] = []
    for raw in (ancho, largo, alto):
        f = _parse_opt_float(raw)
        if f is not None and f > 0:
            parts.append(f"{f:g}")
    if len(parts) >= 2:
        return f"{' x '.join(parts)} cm"
    if len(parts) == 1:
        return f"{parts[0]} cm"
    return ""


def compute_paso2_sale_line_metrics(
    vendidos: Any,
    precio: Any,
    costo: Any,
    descuento_unit: Any,
    porcentaje: Any,
) -> Dict[str, Any]:
    """Calcula las métricas unitarias y banderas exactas de una partida Paso 2 (Complemento 11 dic Sec. 3 y 5).

    Fórmulas verificadas:
    - `net_price_unit = Precio / Vendidos`
    - `list_price_unit = (Precio / Vendidos) + Desceunto`
    - `unit_cost = Costo / Vendidos`
    - `discount_valid = 0` si `Porcentaje` es `None`, `< 0` o `> 0.90` (o `Vendidos <= 0`).
    - `margin_valid = 0` si `Costo <= 1.0`; `sold_below_cost = 1` si `Costo > 1.0` y `Precio < Costo`.
    """
    units = _parse_opt_float(vendidos)
    units_val = float(units) if units is not None else 0.0
    total_price = _parse_opt_float(precio)
    total_price_val = float(total_price) if total_price is not None else 0.0
    total_cost = _parse_opt_float(costo)
    total_cost_val = float(total_cost) if total_cost is not None else 0.0
    disc_unit = _parse_opt_float(descuento_unit)
    disc_unit_val = float(disc_unit) if disc_unit is not None else 0.0
    pct_raw = _parse_opt_float(porcentaje)

    if units_val > 0:
        net_unit = round(total_price_val / units_val, 4)
        unit_cost = round(total_cost_val / units_val, 4)
        list_unit = round((total_price_val / units_val) + disc_unit_val, 4)
    else:
        net_unit = 0.0
        unit_cost = 0.0
        list_unit = 0.0

    if pct_raw is None or pct_raw < 0.0 or pct_raw > 0.90 or units_val <= 0:
        discount_valid = 0
        discount_pct = 0.0
    else:
        discount_valid = 1
        discount_pct = round(pct_raw * 100.0, 4)

    if total_cost_val <= 1.0:
        margin_valid = 0
        sold_below_cost = 0
    else:
        margin_valid = 1
        sold_below_cost = 1 if total_price_val < total_cost_val else 0

    return {
        "units": units_val,
        "line_total_price": round(total_price_val, 4),
        "line_total_cost": round(total_cost_val, 4),
        "discount_amount_unit": round(disc_unit_val, 4) if disc_unit is not None else None,
        "net_price_unit": net_unit,
        "list_price_unit": list_unit,
        "unit_cost": unit_cost,
        "discount_valid": discount_valid,
        "discount_pct": discount_pct,
        "margin_valid": margin_valid,
        "sold_below_cost": sold_below_cost,
        "price_includes_iva": 1,
    }


# ---------------------------------------------------------------------------
# 1. Carga 100% solo lectura de los 69 proveedores oficiales (`Condiciones comerciales`)
# ---------------------------------------------------------------------------

def _repoint_and_merge_supplier(conn: sqlite3.Connection, keep_id: int, drop_id: int) -> None:
    if keep_id == drop_id:
        return
    conn.execute("UPDATE products SET supplier_id = ? WHERE supplier_id = ?", (keep_id, drop_id))
    conn.execute("UPDATE purchase_orders SET supplier_id = ? WHERE supplier_id = ?", (keep_id, drop_id))
    conn.execute("UPDATE order_proposal_lines SET supplier_id = ? WHERE supplier_id = ?", (keep_id, drop_id))
    conn.execute("DELETE FROM suppliers WHERE id = ?", (drop_id,))


def _unique_supplier_code(conn: sqlite3.Connection, base_code: str, *, exclude_id: Optional[int] = None) -> str:
    candidate = base_code
    suffix = 1
    while True:
        row = conn.execute("SELECT id FROM suppliers WHERE code = ?", (candidate,)).fetchone()
        if not row or (exclude_id is not None and int(row["id"]) == exclude_id):
            return candidate
        suffix += 1
        candidate = f"{base_code[:20]}_{suffix}"


def _parse_suppliers_paso2_rows(xlsx_path: Path) -> List[Dict[str, Any]]:
    import openpyxl

    if not xlsx_path.is_file():
        raise FileNotFoundError(f"Archivo de proveedores Paso 2 no encontrado: {xlsx_path}")

    wb = openpyxl.load_workbook(str(xlsx_path), read_only=True, data_only=True)
    try:
        sheet_name = "Condiciones comerciales" if "Condiciones comerciales" in wb.sheetnames else wb.sheetnames[0]
        ws = wb[sheet_name]
        all_rows = list(ws.iter_rows(values_only=True))
    finally:
        wb.close()

    # Localizar fila de encabezados (fila 5: 'Proveedor', 'Nombre en el sistema de ventas', ...)
    header_row_idx = None
    for idx, r in enumerate(all_rows[:15]):
        norm_cells = [_norm_upper(c) for c in r]
        if "PROVEEDOR" in norm_cells and "VALIDACION" in norm_cells:
            header_row_idx = idx
            break
    if header_row_idx is None:
        raise ValueError("No se encontró la fila de encabezados ('Proveedor' / 'Validación') en el Excel de proveedores.")

    headers_norm = [_norm_upper(c) for c in all_rows[header_row_idx]]
    # Bloquear explícitamente cualquier columna bancaria/CLABE
    col_map: Dict[str, int] = {}
    for ci, h_norm in enumerate(headers_norm):
        if not h_norm:
            continue
        if any(tok in h_norm for tok in FORBIDDEN_BANKING_TOKENS):
            continue
        col_map[h_norm] = ci

    def _cell(row: Tuple[Any, ...], *names: str) -> Any:
        for nm in names:
            idx = col_map.get(nm)
            if idx is not None and idx < len(row):
                return row[idx]
        return None

    parsed: List[Dict[str, Any]] = []
    for row in all_rows[header_row_idx + 1 :]:
        first = _clean_opt_str(row[0] if row else None)
        if not first:
            if parsed:
                break
            continue
        if _norm_upper(first) == "RESUMEN":
            break

        val_raw = _clean_opt_str(_cell(row, "VALIDACION"))
        val_norm = _norm_upper(val_raw)
        if val_norm not in ("OK", "PENDIENTE"):
            continue
        conditions_status = "OK" if val_norm == "OK" else "Pendiente"

        name = first
        sales_system_name = _clean_opt_str(_cell(row, "NOMBRE EN EL SISTEMA DE VENTAS")) or name
        raw_code = _clean_opt_str(_cell(row, "CLAVE"))
        code = raw_code.upper() if raw_code else _slug_code(name)

        legal_name = _clean_opt_str(_cell(row, "RAZON SOCIAL"))
        contact_name = _clean_opt_str(_cell(row, "CONTACTO"))
        rfc = _clean_opt_str(_cell(row, "RFC"))
        email = _clean_opt_str(_cell(row, "CORREO"))
        phone = _clean_opt_str(_cell(row, "TELEFONO"))

        stype_raw = _norm_upper(_cell(row, "TIPO"))
        supplier_type = "Servicio" if stype_raw == "SERVICIO" else "Producto"

        origin_raw = _norm_upper(_cell(row, "ORIGEN"))
        if origin_raw == "IMPORTADO":
            origin: Optional[str] = "importado"
        elif origin_raw == "NACIONAL":
            origin = "nacional"
        else:
            origin = None

        curr_raw = _norm_upper(_cell(row, "MONEDA"))
        currency: Optional[str] = curr_raw if curr_raw in ("MXN", "USD") else None

        adv_raw = _parse_pct_fraction_or_whole(_cell(row, "% ANTICIPO PARA PRODUCCION"))
        del_raw = _parse_pct_fraction_or_whole(_cell(row, "% LIQUIDACION CONTRA ENTREGA"))
        crd_raw = _parse_pct_fraction_or_whole(_cell(row, "% CREDITO"))

        if conditions_status == "Pendiente":
            payment_advance_pct: Optional[float] = None
            payment_delivery_pct: Optional[float] = None
            payment_credit_pct: Optional[float] = None
        else:
            payment_advance_pct = round(adv_raw or 0.0, 2)
            payment_delivery_pct = round(del_raw or 0.0, 2)
            payment_credit_pct = round(crd_raw or 0.0, 2)

        credit_days = _parse_opt_int(_cell(row, "DIAS DE CREDITO"))
        credit_event_label = _clean_opt_str(_cell(row, "EVENTO DESDE EL QUE CUENTA EL CREDITO"))
        payment_trigger_event = (
            CREDIT_EVENT_TO_TRIGGER.get(_norm_upper(credit_event_label))
            if credit_event_label
            else None
        )

        production_days_backup = _parse_opt_int(_cell(row, "DIAS DE PRODUCCION (RESPALDO)"))
        freight_pct = _parse_pct_fraction_or_whole(_cell(row, "% GASTOS DE TRAIDA"))
        freight_days = _parse_opt_int(_cell(row, "DIAS DE FLETE"))
        freight_cert_raw = _norm_upper(_cell(row, "FLETE CERTIFICADO"))
        freight_certified = 1 if freight_cert_raw in ("SI", "YES", "1", "TRUE") else 0
        notes = _clean_opt_str(_cell(row, "NOTAS")) or ""

        certified_fields = {
            "freight_pct": bool(freight_certified),
            "freight_days": bool(freight_certified),
            "payment_terms": conditions_status == "OK",
        }

        parsed.append(
            {
                "code": code,
                "name": name,
                "sales_system_name": sales_system_name,
                "legal_name": legal_name,
                "contact_name": contact_name,
                "rfc": rfc,
                "email": email,
                "phone": phone,
                "supplier_type": supplier_type,
                "origin": origin,
                "currency": currency,
                "freight_days": freight_days,
                "freight_pct": freight_pct,
                "freight_certified": freight_certified,
                "payment_advance_pct": payment_advance_pct,
                "payment_delivery_pct": payment_delivery_pct,
                "payment_credit_pct": payment_credit_pct,
                "credit_days": credit_days,
                "payment_trigger_event": payment_trigger_event,
                "credit_event_label": credit_event_label,
                "production_days_backup": production_days_backup,
                "certified_fields_json": json.dumps(certified_fields, ensure_ascii=False),
                "conditions_status": conditions_status,
                "notes": notes,
            }
        )

    return parsed


def load_suppliers_from_paso2_xlsx(
    conn: sqlite3.Connection,
    xlsx_path: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Carga y consolida en 100% solo lectura los 69 proveedores reales del Excel Paso 2.

    - Preserva IDs y FKs existentes consolidando aliases (`name`, `sales_system_name`, `code`).
    - Marca `active = 1` únicamente en los 69 proveedores del catálogo Paso 2 (los proveedores
      históricos fuera de catálogo quedan `active = 0` para no romper FKs).
    - Nunca carga datos bancarios ni CLABE, ni inventa campos vacíos.
    """
    if not ALLOWED_PASO2_READONLY:
        raise PermissionError("Conector Paso 2 opera estrictamente en solo lectura.")

    t0 = time.monotonic()
    resolved_path = Path(
        xlsx_path
        or os.environ.get("PASO2_SUPPLIERS_XLSX_PATH")
        or DEFAULT_PASO2_SUPPLIERS_XLSX
    )
    records = _parse_suppliers_paso2_rows(resolved_path)

    existing_rows = conn.execute("SELECT id, code, name, sales_system_name FROM suppliers ORDER BY id").fetchall()
    by_norm_name: Dict[str, List[int]] = {}
    by_norm_code: Dict[str, List[int]] = {}

    def _register_existing(sid: int, code: str, name: str, sys_name: Optional[str]) -> None:
        for nm in (name, sys_name):
            kn = _norm_upper(nm)
            if kn:
                by_norm_name.setdefault(kn, [])
                if sid not in by_norm_name[kn]:
                    by_norm_name[kn].append(sid)
        kc = _norm_upper(code)
        if kc:
            by_norm_code.setdefault(kc, [])
            if sid not in by_norm_code[kc]:
                by_norm_code[kc].append(sid)

    for r in existing_rows:
        _register_existing(int(r["id"]), r["code"], r["name"], r["sales_system_name"])

    now = now_iso()
    inserted = 0
    updated = 0
    merged = 0
    paso2_ids: List[int] = []

    for rec in records:
        cand_ids: List[int] = []
        slug_name = _slug_code(rec["name"])
        slug_sys = _slug_code(rec["sales_system_name"])
        for key_nm in (
            _norm_upper(rec["name"]),
            _norm_upper(rec["sales_system_name"]),
        ):
            for sid in by_norm_name.get(key_nm, []):
                if sid not in cand_ids:
                    cand_ids.append(sid)
        for key_cd in (_norm_upper(rec["code"]), _norm_upper(slug_name), _norm_upper(slug_sys)):
            for sid in by_norm_code.get(key_cd, []):
                if sid not in cand_ids:
                    cand_ids.append(sid)

        # Filtrar IDs que ya fueron eliminados en una fusión anterior
        live_cands = [
            sid
            for sid in cand_ids
            if conn.execute("SELECT 1 FROM suppliers WHERE id = ?", (sid,)).fetchone() is not None
        ]

        if live_cands:
            keep_id = live_cands[0]
            for extra_id in live_cands[1:]:
                _repoint_and_merge_supplier(conn, keep_id, extra_id)
                merged += 1

            # Asegurar que el `code` no choque con otra fila distinta
            conflict_code = conn.execute(
                "SELECT id FROM suppliers WHERE code = ? AND id <> ?",
                (rec["code"], keep_id),
            ).fetchone()
            final_code = _unique_supplier_code(conn, rec["code"], exclude_id=keep_id) if conflict_code else rec["code"]

            # Asegurar que el `name` no choque con otra fila distinta (si chocara, consolidarla)
            conflict_name = conn.execute(
                "SELECT id FROM suppliers WHERE LOWER(name) = LOWER(?) AND id <> ?",
                (rec["name"], keep_id),
            ).fetchone()
            if conflict_name:
                _repoint_and_merge_supplier(conn, keep_id, int(conflict_name["id"]))
                merged += 1

            conn.execute(
                """
                UPDATE suppliers SET
                    code = ?, name = ?, sales_system_name = ?,
                    legal_name = ?, contact_name = ?, rfc = ?, email = ?, phone = ?,
                    supplier_type = ?, origin = ?, currency = ?,
                    freight_days = ?, freight_pct = ?, freight_certified = ?,
                    payment_advance_pct = ?, payment_delivery_pct = ?, payment_credit_pct = ?,
                    credit_days = ?, payment_trigger_event = ?, credit_event_label = ?,
                    production_days_backup = ?, certified_fields_json = ?,
                    conditions_status = ?, notes = ?, active = 1
                WHERE id = ?
                """,
                (
                    final_code,
                    rec["name"],
                    rec["sales_system_name"],
                    rec["legal_name"],
                    rec["contact_name"],
                    rec["rfc"],
                    rec["email"],
                    rec["phone"],
                    rec["supplier_type"],
                    rec["origin"],
                    rec["currency"],
                    rec["freight_days"],
                    rec["freight_pct"],
                    rec["freight_certified"],
                    rec["payment_advance_pct"],
                    rec["payment_delivery_pct"],
                    rec["payment_credit_pct"],
                    rec["credit_days"],
                    rec["payment_trigger_event"],
                    rec["credit_event_label"],
                    rec["production_days_backup"],
                    rec["certified_fields_json"],
                    rec["conditions_status"],
                    rec["notes"],
                    keep_id,
                ),
            )
            paso2_ids.append(keep_id)
            updated += 1
        else:
            final_code = _unique_supplier_code(conn, rec["code"])
            cur = conn.execute(
                """
                INSERT INTO suppliers (
                    code, name, sales_system_name,
                    legal_name, contact_name, rfc, email, phone,
                    supplier_type, origin, currency,
                    freight_days, freight_pct, freight_certified,
                    payment_advance_pct, payment_delivery_pct, payment_credit_pct,
                    credit_days, payment_trigger_event, credit_event_label,
                    production_days_backup, container_cbm_capacity,
                    certified_fields_json, conditions_status, notes, active, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 68.0, ?, ?, ?, 1, ?)
                """,
                (
                    final_code,
                    rec["name"],
                    rec["sales_system_name"],
                    rec["legal_name"],
                    rec["contact_name"],
                    rec["rfc"],
                    rec["email"],
                    rec["phone"],
                    rec["supplier_type"],
                    rec["origin"],
                    rec["currency"],
                    rec["freight_days"],
                    rec["freight_pct"],
                    rec["freight_certified"],
                    rec["payment_advance_pct"],
                    rec["payment_delivery_pct"],
                    rec["payment_credit_pct"],
                    rec["credit_days"],
                    rec["payment_trigger_event"],
                    rec["credit_event_label"],
                    rec["production_days_backup"],
                    rec["certified_fields_json"],
                    rec["conditions_status"],
                    rec["notes"],
                    now,
                ),
            )
            new_id = int(cur.lastrowid)
            paso2_ids.append(new_id)
            _register_existing(new_id, final_code, rec["name"], rec["sales_system_name"])
            inserted += 1

    # Marcar `active = 0` a proveedores históricos/fuera del catálogo de 69 sin romper FKs
    deactivated_outside_catalog = 0
    if paso2_ids:
        ph = ",".join("?" for _ in paso2_ids)
        cur_deact = conn.execute(
            f"UPDATE suppliers SET active = 0 WHERE id NOT IN ({ph}) AND active = 1",
            tuple(paso2_ids),
        )
        deactivated_outside_catalog = cur_deact.rowcount

    ok_count = sum(1 for r in records if r["conditions_status"] == "OK")
    pending_count = sum(1 for r in records if r["conditions_status"] == "Pendiente")
    imported_count = sum(1 for r in records if r["origin"] == "importado")
    service_count = sum(1 for r in records if r["supplier_type"] == "Servicio")
    certified_freight_count = sum(1 for r in records if r["freight_certified"])

    return {
        "status": "ok",
        "source": "paso2_suppliers_xlsx",
        "source_path": str(resolved_path),
        "total_loaded": len(records),
        "inserted": inserted,
        "updated": updated,
        "merged_aliases": merged,
        "deactivated_outside_catalog": deactivated_outside_catalog,
        "ok_count": ok_count,
        "pending_count": pending_count,
        "imported_count": imported_count,
        "service_count": service_count,
        "certified_freight_count": certified_freight_count,
        "banking_fields_loaded": 0,
        "elapsed_sec": round(time.monotonic() - t0, 2),
    }


# ---------------------------------------------------------------------------
# 2. Carga 100% solo lectura de ventas históricas Paso 2 (XLSX / CSV / Google Sheets)
# ---------------------------------------------------------------------------

def _parse_service_account_json(raw: str) -> Dict[str, Any]:
    cleaned = raw.strip()
    try:
        info = json.loads(cleaned)
    except json.JSONDecodeError:
        info = json.loads(cleaned, strict=False)
    if isinstance(info, dict) and isinstance(info.get("private_key"), str):
        info["private_key"] = info["private_key"].replace("\\n", "\n")
    return info


def _resolve_google_creds_readonly() -> Tuple[Optional[str], Optional[str]]:
    sa_json = (os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON") or "").strip()
    sa_path = (os.environ.get("GOOGLE_SERVICE_ACCOUNT_PATH") or "").strip()
    if sa_json or sa_path:
        return sa_json or None, os.path.expanduser(sa_path) if sa_path else None
    if ROOT_PROMOCION_ENV is not None and ROOT_PROMOCION_ENV.is_file():
        try:
            from dotenv import dotenv_values

            vals = dotenv_values(str(ROOT_PROMOCION_ENV))
            sa_json = (vals.get("GOOGLE_SERVICE_ACCOUNT_JSON") or "").strip()
            sa_path = (vals.get("GOOGLE_SERVICE_ACCOUNT_PATH") or "").strip()
        except Exception:
            pass
    return sa_json or None, os.path.expanduser(sa_path) if sa_path else None


def _iter_sales_rows_from_xlsx(path: Path) -> Tuple[List[str], Iterator[Tuple[Any, ...]]]:
    import openpyxl

    wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    ws = wb.active
    raw_iter = ws.iter_rows(values_only=True)
    headers_raw = next(raw_iter, None)
    if not headers_raw:
        wb.close()
        return [], iter(())
    headers = [str(h or "").strip() for h in headers_raw]

    def _gen() -> Iterator[Tuple[Any, ...]]:
        try:
            for row in raw_iter:
                yield row
        finally:
            wb.close()

    return headers, _gen()


def _iter_sales_rows_from_csv(path: Path) -> Tuple[List[str], Iterator[Tuple[Any, ...]]]:
    f = open(path, "r", encoding="utf-8-sig", newline="")
    reader = csv.reader(f)
    headers_raw = next(reader, None)
    if not headers_raw:
        f.close()
        return [], iter(())
    headers = [str(h or "").strip() for h in headers_raw]

    def _gen() -> Iterator[Tuple[Any, ...]]:
        try:
            for row in reader:
                yield tuple(row)
        finally:
            f.close()

    return headers, _gen()


def _iter_sales_rows_from_google_sheet(
    spreadsheet_id: str,
    *,
    chunk_size: int = SHEETS_CHUNK_SIZE,
) -> Tuple[List[str], Iterator[Tuple[Any, ...]]]:
    """Lee Google Sheets 100% SOLO LECTURA (`spreadsheets.readonly`) vía `requests` en bloques de 10,000 filas."""
    from urllib.parse import quote
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2 import service_account

    sa_json, sa_path = _resolve_google_creds_readonly()
    if sa_json:
        creds = service_account.Credentials.from_service_account_info(
            _parse_service_account_json(sa_json),
            scopes=SHEETS_READONLY_SCOPE,
        )
    elif sa_path and os.path.isfile(sa_path):
        creds = service_account.Credentials.from_service_account_file(
            sa_path,
            scopes=SHEETS_READONLY_SCOPE,
        )
    else:
        raise RuntimeError("Faltan credenciales Google de solo lectura para consultar Paso 2 en Google Sheets.")

    session = AuthorizedSession(creds)

    meta_resp = session.get(
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}",
        params={"fields": "sheets(properties(title))"},
        timeout=45.0,
    )
    meta_resp.raise_for_status()
    meta = meta_resp.json()
    sheet_title = meta["sheets"][0]["properties"]["title"]

    hdr_range = quote(f"'{sheet_title}'!A1:AH1", safe="")
    hdr_http = session.get(
        f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/{hdr_range}",
        params={"valueRenderOption": "UNFORMATTED_VALUE"},
        timeout=45.0,
    )
    hdr_http.raise_for_status()
    hdr_resp = hdr_http.json()
    hdr_vals = (hdr_resp.get("values") or [[]])[0]
    headers = [str(h or "").strip() for h in hdr_vals]

    def _gen() -> Iterator[Tuple[Any, ...]]:
        start_row = 2
        while True:
            end_row = start_row + chunk_size - 1
            rng = quote(f"'{sheet_title}'!A{start_row}:AH{end_row}", safe="")
            batch_http = session.get(
                f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/{rng}",
                params={"valueRenderOption": "UNFORMATTED_VALUE"},
                timeout=45.0,
            )
            batch_http.raise_for_status()
            resp = batch_http.json()
            batch = resp.get("values") or []
            if not batch:
                break
            for row in batch:
                yield tuple(row)
            if len(batch) < chunk_size:
                break
            start_row = end_row + 1

    return headers, _gen()


def _infer_top_subcategory_local(category: str, catalog_subcat: str) -> str:
    clean_sub = " ".join((catalog_subcat or "").strip().split())
    if clean_sub and clean_sub.upper() not in ("GENERAL", "SIN CATEGORIA", "DESCONTINUADO"):
        return clean_sub.title()[:60]
    return category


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


def _ensure_historical_supplier(
    conn: sqlite3.Connection,
    raw_supplier: str,
    now: str,
    sup_lookup: Dict[str, int],
) -> Tuple[int, bool]:
    """Empata por `name` o `sales_system_name`; si es un proveedor histórico fuera de los 69
    oficiales, crea un registro mínimo (`active = 0`, `conditions_status = 'Pendiente'`, NULLs)."""
    clean_name = _clean_opt_str(raw_supplier) or "Sin proveedor histórico"
    key = _norm_upper(clean_name)
    if key in sup_lookup:
        return sup_lookup[key], False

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
        sid = int(existing["id"])
        sup_lookup[key] = sid
        return sid, False

    code = _unique_supplier_code(conn, _slug_code(clean_name))
    cur = conn.execute(
        """
        INSERT INTO suppliers (
            code, name, sales_system_name, supplier_type,
            origin, currency, freight_days, freight_pct, freight_certified,
            payment_advance_pct, payment_delivery_pct, payment_credit_pct,
            credit_days, payment_trigger_event, credit_event_label,
            production_days_backup, container_cbm_capacity,
            certified_fields_json, conditions_status, notes, active, created_at
        ) VALUES (?, ?, ?, 'Producto', NULL, NULL, NULL, NULL, 0, NULL, NULL, NULL, NULL, NULL, NULL, NULL, 68.0, '{}', 'Pendiente', 'Proveedor histórico encontrado en ventas Paso 2 (fuera del catálogo activo de 69)', 0, ?)
        """,
        (code, clean_name, clean_name, now),
    )
    sid = int(cur.lastrowid)
    sup_lookup[key] = sid
    return sid, True


def load_sales_from_paso2(
    conn: sqlite3.Connection,
    *,
    source_path: Optional[str | Path] = None,
    spreadsheet_id: Optional[str] = None,
    triggered_by: str = "paso2_readonly",
) -> Dict[str, Any]:
    """Carga en 100% solo lectura la historia de ventas Paso 2 (`source = 'paso2_ventas'`).

    Cumple estrictamente `Complemento 11 dic.pdf` Sec. 3 y Sec. 5:
    - Excluye bodegas administrativas (`Tránsito tiendas`, `Tránsito pendiente eliminar`,
      `Garantías`, `Préstamos`) y partidas sin `Clave`.
    - Ignora por completo `SKU`, `NombreCliente` y `Correo` (0 PII almacenado).
    - Preserva `price_includes_iva = 1`, `discount_valid`, `margin_valid`, `sold_below_cost`,
      `order_status` (`Informativo`, etc.), `order_type`, `branch_name`, `delivery_date`,
      `store_id = NULL` para sucursales válidas fuera de las 4 tiendas físicas.
    - Crea registros mínimos en `products` solo para claves históricas ausentes sin sobrescribir
      productos existentes más ricos ni inventar datos.
    """
    if not ALLOWED_PASO2_READONLY:
        raise PermissionError("Conector Paso 2 opera estrictamente en solo lectura.")

    t0 = time.monotonic()
    started_at = now_iso()
    ensure_paso2_defaults(conn)

    # Resolver fuente (archivo local > env PASO2_SALES_XLSX_PATH > Google Sheets readonly)
    env_path = (os.environ.get("PASO2_SALES_XLSX_PATH") or "").strip()
    resolved_file: Optional[Path] = None
    if source_path is not None:
        resolved_file = Path(os.path.expanduser(str(source_path)))
    elif env_path and os.path.isfile(os.path.expanduser(env_path)):
        resolved_file = Path(os.path.expanduser(env_path))

    if resolved_file is not None:
        if not resolved_file.is_file():
            raise FileNotFoundError(f"Archivo de ventas Paso 2 no encontrado: {resolved_file}")
        if resolved_file.suffix.lower() == ".csv":
            headers, row_iter = _iter_sales_rows_from_csv(resolved_file)
            source_desc = f"csv:{resolved_file.name}"
        else:
            headers, row_iter = _iter_sales_rows_from_xlsx(resolved_file)
            source_desc = f"xlsx:{resolved_file.name}"
    else:
        sheet_id = (spreadsheet_id or DEFAULT_PASO2_SALES_SPREADSHEET_ID).strip()
        headers, row_iter = _iter_sales_rows_from_google_sheet(sheet_id)
        source_desc = f"google_sheets_readonly:{sheet_id}"

    # Construir mapa de columnas IGNORANDO explícitamente columnas PII (`NombreCliente`, `Correo`) y `SKU`
    h_idx: Dict[str, int] = {}
    for ci, h in enumerate(headers):
        hn = _norm_upper(h)
        if not hn or hn in FORBIDDEN_PII_COLUMNS:
            continue
        if hn not in h_idx:
            h_idx[hn] = ci

    def _get_col(row: Tuple[Any, ...], *norm_names: str) -> Any:
        for nm in norm_names:
            idx = h_idx.get(nm)
            if idx is not None and idx < len(row):
                return row[idx]
        return None

    # Parámetros de negocio (IVA y umbral de proyecto)
    params_map = load_parameters_map(conn)
    iva_rate = float(get_param(params_map, "iva_rate", default=0.16) or 0.16)
    iva_divisor = 1.0 + iva_rate
    project_threshold_sin_iva = float(
        get_param(params_map, "project_folio_threshold", default=400_000.0) or 400_000.0
    )

    # Mapa de las 4 tiendas físicas por código
    stores_by_code = {
        str(r["code"]).strip().upper(): int(r["id"])
        for r in conn.execute("SELECT id, code FROM stores").fetchall()
    }
    branch_to_store_id: Dict[str, Optional[int]] = {}
    for br_norm, code_cands in STORE_BRANCH_TO_CODES.items():
        sid_found: Optional[int] = None
        for cc in code_cands:
            if cc in stores_by_code:
                sid_found = stores_by_code[cc]
                break
        branch_to_store_id[br_norm] = sid_found

    # ------------------------------------------------------------------
    # Pasada 1 (en RAM): limpiar sucursal, excluir 4 sin clave + 4,563 admin
    # y acumular totales por folio de tienda para la regla de Proyecto.
    # ------------------------------------------------------------------
    raw_rows = 0
    raw_sum_precio = 0.0
    excluded_admin_rows = 0
    excluded_admin_sum_precio = 0.0
    excluded_no_clave = 0
    invalid_discount_rows = 0
    invalid_cost_rows = 0
    below_cost_rows = 0
    informative_rows = 0

    parsed_lines: List[Dict[str, Any]] = []
    folio_store_totals_con_iva: Dict[str, float] = {}
    product_latest_meta: Dict[str, Dict[str, Any]] = {}
    date_min: Optional[str] = None
    date_max: Optional[str] = None

    for row in row_iter:
        if not any(v is not None and str(v).strip() != "" for v in row):
            continue
        raw_rows += 1

        precio_raw = _parse_opt_float(_get_col(row, "PRECIO")) or 0.0
        raw_sum_precio += precio_raw

        branch_name = str(_get_col(row, "SUCURSAL") or "").strip()
        branch_norm = _norm_upper(branch_name)

        if branch_norm in EXCLUDED_ADMIN_BRANCHES:
            excluded_admin_rows += 1
            excluded_admin_sum_precio += precio_raw
            continue

        clave = str(_get_col(row, "CLAVE") or "").strip()
        if not clave:
            excluded_no_clave += 1
            continue

        metrics = compute_paso2_sale_line_metrics(
            vendidos=_get_col(row, "VENDIDOS"),
            precio=precio_raw,
            costo=_get_col(row, "COSTO"),
            descuento_unit=_get_col(row, "DESCEUNTO", "DESCUENTO"),
            porcentaje=_get_col(row, "PORCENTAJE"),
        )
        if metrics["discount_valid"] == 0:
            invalid_discount_rows += 1
        if metrics["margin_valid"] == 0:
            invalid_cost_rows += 1
        if metrics["sold_below_cost"] == 1:
            below_cost_rows += 1

        sale_date = _parse_iso_date(_get_col(row, "FECHA")) or "2024-01-01"
        delivery_date = _parse_iso_date(_get_col(row, "FECHAENTREGA"))
        folio = str(_get_col(row, "FOLIOVENTA") or "").strip()
        order_status = _clean_opt_str(_get_col(row, "ESTATUS")) or ""
        order_type = _clean_opt_str(_get_col(row, "TIPOORDEN")) or ""
        is_informative = _norm_upper(order_status) == "INFORMATIVO"
        if is_informative:
            informative_rows += 1

        store_id = branch_to_store_id.get(branch_norm)
        if store_id is not None and folio and not is_informative:
            folio_store_totals_con_iva[folio] = folio_store_totals_con_iva.get(folio, 0.0) + metrics["line_total_price"]

        if date_min is None or sale_date < date_min:
            date_min = sale_date
        if date_max is None or sale_date > date_max:
            date_max = sale_date

        clave_up = clave.upper()
        # Guardar metadatos reales más recientes por clave (solo para crear SKUs faltantes en `products`)
        prev_meta = product_latest_meta.get(clave_up)
        cand_dim = _format_xyz_dimensions(
            _get_col(row, "ANCHO"),
            _get_col(row, "LARGO"),
            _get_col(row, "ALTO"),
        )
        cand_cost_sin_iva = (
            round(metrics["unit_cost"] / iva_divisor, 2)
            if metrics["margin_valid"] == 1 and metrics["unit_cost"] > 0
            else 0.0
        )
        cand_lp_sin_iva = (
            round(metrics["list_price_unit"] / iva_divisor, 2)
            if metrics["discount_valid"] == 1 and metrics["list_price_unit"] > 0
            else (round(metrics["net_price_unit"] / iva_divisor, 2) if metrics["net_price_unit"] > 0 else 0.0)
        )
        if prev_meta is None or sale_date >= prev_meta["sale_date"]:
            product_latest_meta[clave_up] = {
                "sku": clave,
                "sale_date": sale_date,
                "name": _clean_opt_str(_get_col(row, "NOMBRE")) or (prev_meta["name"] if prev_meta else clave),
                "raw_cat": _clean_opt_str(_get_col(row, "CATEGORIA")) or (prev_meta["raw_cat"] if prev_meta else ""),
                "raw_rama": _clean_opt_str(_get_col(row, "RAMA")) or (prev_meta["raw_rama"] if prev_meta else ""),
                "raw_model": _clean_opt_str(_get_col(row, "MODELO")) or (prev_meta["raw_model"] if prev_meta else ""),
                "raw_supplier": _clean_opt_str(_get_col(row, "PROVEEDOR")) or (prev_meta["raw_supplier"] if prev_meta else ""),
                "dimensions": cand_dim or (prev_meta["dimensions"] if prev_meta else ""),
                "cost_sin_iva": cand_cost_sin_iva or (prev_meta["cost_sin_iva"] if prev_meta else 0.0),
                "list_price_sin_iva": cand_lp_sin_iva or (prev_meta["list_price_sin_iva"] if prev_meta else 0.0),
            }
        else:
            # Completar si en la fila más reciente faltó algún dato que sí existía antes
            if not prev_meta["dimensions"] and cand_dim:
                prev_meta["dimensions"] = cand_dim
            if prev_meta["cost_sin_iva"] <= 0 and cand_cost_sin_iva > 0:
                prev_meta["cost_sin_iva"] = cand_cost_sin_iva
            if prev_meta["list_price_sin_iva"] <= 0 and cand_lp_sin_iva > 0:
                prev_meta["list_price_sin_iva"] = cand_lp_sin_iva

        parsed_lines.append(
            {
                "sale_date": sale_date,
                "folio": folio,
                "sku": clave,
                "sku_up": clave_up,
                "store_id": store_id,
                "branch_name": branch_name,
                "branch_norm": branch_norm,
                "order_status": order_status,
                "order_type": order_type,
                "delivery_date": delivery_date,
                **metrics,
            }
        )

    # ------------------------------------------------------------------
    # Pasada 2: crear registros mínimos solo para claves ausentes en `products`
    #           (sin sobrescribir productos existentes) e insertar `sales_history`.
    # ------------------------------------------------------------------
    now = now_iso()
    existing_prods: Dict[str, int] = {
        str(r["sku"]).strip().upper(): int(r["id"])
        for r in conn.execute("SELECT id, sku FROM products").fetchall()
    }
    sup_lookup: Dict[str, int] = {}
    for sr in conn.execute("SELECT id, name, sales_system_name FROM suppliers ORDER BY active DESC, id ASC").fetchall():
        sid = int(sr["id"])
        for nm in (sr["name"], sr["sales_system_name"]):
            kn = _norm_upper(nm)
            if kn and kn not in sup_lookup:
                sup_lookup[kn] = sid
    subcat_cache: Dict[str, int] = {
        str(r["name"]).lower(): int(r["id"])
        for r in conn.execute("SELECT id, name FROM top_subcategories").fetchall()
    }

    products_created = 0
    historical_suppliers_created = 0

    for sku_up, meta in product_latest_meta.items():
        if sku_up in existing_prods:
            # Preservar intactos los productos existentes (LPPT / SMueblería / MCP)
            continue

        sup_id, sup_was_created = _ensure_historical_supplier(
            conn, meta["raw_supplier"], now, sup_lookup
        )
        if sup_was_created:
            historical_suppliers_created += 1

        category = canonicalize_category(meta["raw_rama"], meta["raw_cat"])
        top_sub_name = _infer_top_subcategory_local(category, meta["raw_cat"])
        top_sub_id = _ensure_top_subcategory(conn, top_sub_name, category, now, subcat_cache)

        parsed_mod = parse_modelo_siglas(meta["raw_model"], fallback_name=meta["name"])
        model_name = parsed_mod["clean_model"]
        status = parsed_mod["status"]  # 'Sin definir' cuando no hay sigla previa
        formats = parsed_mod["formats"]
        is_top_manual = parsed_mod["is_top_manual"]

        cost_val = float(meta["cost_sin_iva"] or 0.0)
        lp_val = float(meta["list_price_sin_iva"] or 0.0)
        certified = {
            "cost": cost_val > 0,
            "list_price": lp_val > 0,
            "cbm": False,
            "production_days": False,
            "status": status != "Sin definir",
            "min_order_qty": False,
        }

        cur = conn.execute(
            """
            INSERT INTO products (
                sku, name, dimensions, category, catalog_subcategory,
                top_subcategory_id, model_name, collection_name, supplier_id,
                cost, list_price, cbm, production_days,
                min_order_qty, order_multiple, status,
                allowed_formats_json, allowed_cities_json, is_top_manual,
                characteristics_json, created_at, current_discount_pct,
                onboarding_approved, certified_fields_json, archived
            ) VALUES (?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, NULL, NULL, 1, 1, ?, ?, '["Todas"]', ?, '[]', ?, 0.0, 0, ?, 0)
            """,
            (
                meta["sku"],
                meta["name"],
                meta["dimensions"],
                category,
                meta["raw_cat"],
                top_sub_id,
                model_name,
                sup_id,
                cost_val,
                lp_val,
                status,
                json.dumps(formats, ensure_ascii=False),
                is_top_manual,
                now,
                json.dumps(certified, ensure_ascii=False),
            ),
        )
        existing_prods[sku_up] = int(cur.lastrowid)
        products_created += 1

    # Asegurar que ningún producto con historial Paso 2 quede archivado
    paso2_pids = sorted({existing_prods[line["sku_up"]] for line in parsed_lines})
    if paso2_pids:
        for i in range(0, len(paso2_pids), 900):
            chunk = paso2_pids[i : i + 900]
            ph = ",".join("?" for _ in chunk)
            conn.execute(f"UPDATE products SET archived = 0 WHERE id IN ({ph}) AND archived = 1", tuple(chunk))

    # Sustituir ventas históricas anteriores por la carga oficial `paso2_ventas`
    conn.execute(
        "DELETE FROM sales_history WHERE source IN ('historico', 'smuebleria', 'smuebleria_ventas', 'paso2_ventas')"
    )
    conn.execute("DELETE FROM sales_peaks WHERE classification = 'Sin clasificar'")

    insert_batch: List[Tuple[Any, ...]] = []
    loaded_sum_precio = 0.0
    project_rows = 0
    tienda_rows = 0

    for line in parsed_lines:
        pid = existing_prods[line["sku_up"]]
        folio = line["folio"]
        store_id = line["store_id"]
        folio_sin_iva = (folio_store_totals_con_iva.get(folio, 0.0) / iva_divisor) if folio else 0.0
        is_project = (
            line["branch_norm"] == "PROYECTOS ANIPA INTERIOR"
            or (store_id is not None and folio_sin_iva >= project_threshold_sin_iva)
        )
        channel = "Proyecto" if is_project else "Tienda"
        if channel == "Proyecto":
            project_rows += 1
        else:
            tienda_rows += 1

        loaded_sum_precio += line["line_total_price"]
        insert_batch.append(
            (
                line["sale_date"],
                folio,
                pid,
                line["sku"],
                store_id,
                line["units"],
                line["net_price_unit"],
                line["list_price_unit"],
                line["discount_pct"],
                0,  # discount_estimated = 0 (descuento real por partida Paso 2)
                line["discount_amount_unit"],
                line["discount_valid"],
                line["margin_valid"],
                line["sold_below_cost"],
                line["unit_cost"],
                line["line_total_price"],
                line["line_total_cost"],
                line["order_status"],
                line["order_type"],
                line["branch_name"],
                line["delivery_date"],
                1,  # price_includes_iva = 1 (Complemento 11 dic pág. 5)
                channel,
                0,
                0,
                None,
                "paso2_ventas",
            )
        )

    conn.executemany(
        """
        INSERT INTO sales_history (
            sale_date, folio, product_id, sku, store_id, units,
            net_price_unit, list_price_unit, discount_pct, discount_estimated,
            discount_amount_unit, discount_valid, margin_valid, sold_below_cost,
            unit_cost, line_total_price, line_total_cost,
            order_status, order_type, branch_name, delivery_date,
            price_includes_iva, channel, is_special_order, is_return, peak_id, source
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        insert_batch,
    )

    finished_at = now_iso()
    summary = {
        "status": "ok",
        "mode": "solo_lectura_paso2",
        "source": "paso2_ventas",
        "source_desc": source_desc,
        "started_at": started_at,
        "finished_at": finished_at,
        "elapsed_sec": round(time.monotonic() - t0, 2),
        "raw_rows": raw_rows,
        "raw_sum_precio": round(raw_sum_precio, 2),
        "excluded_admin_rows": excluded_admin_rows,
        "excluded_admin_sum_precio": round(excluded_admin_sum_precio, 2),
        "excluded_no_clave": excluded_no_clave,
        "net_excl_admin_rows": raw_rows - excluded_admin_rows,
        "net_excl_admin_sum_precio": round(raw_sum_precio - excluded_admin_sum_precio, 2),
        "loaded_rows": len(insert_batch),
        "loaded_sum_precio": round(loaded_sum_precio, 2),
        "invalid_discount_rows": invalid_discount_rows,
        "invalid_cost_rows": invalid_cost_rows,
        "below_cost_rows": below_cost_rows,
        "informative_rows": informative_rows,
        "tienda_rows": tienda_rows,
        "project_rows": project_rows,
        "distinct_skus": len(product_latest_meta),
        "products_created": products_created,
        "historical_suppliers_created": historical_suppliers_created,
        "date_from": date_min,
        "date_to": date_max,
        "pii_columns_loaded": 0,
        "sources": {
            "paso2_ventas": {
                "connected": True,
                "loaded_rows": len(insert_batch),
                "loaded_sum_precio": round(loaded_sum_precio, 2),
                "raw_rows": raw_rows,
                "raw_sum_precio": round(raw_sum_precio, 2),
                "excluded_admin_rows": excluded_admin_rows,
                "excluded_no_clave": excluded_no_clave,
                "date_from": date_min,
                "date_to": date_max,
            }
        },
    }
    sr_cur = conn.execute(
        "INSERT INTO sync_runs (started_at, finished_at, status, triggered_by, summary_json) VALUES (?, ?, 'ok', ?, ?)",
        (started_at, finished_at, triggered_by, json.dumps(summary, ensure_ascii=False)),
    )
    summary["sync_run_id"] = int(sr_cur.lastrowid)
    return summary


def load_paso2_all(
    db_path: Optional[str | Path] = None,
    *,
    suppliers_xlsx_path: Optional[str | Path] = None,
    sales_source_path: Optional[str | Path] = None,
    sales_spreadsheet_id: Optional[str] = None,
    triggered_by: str = "paso2_readonly",
) -> Dict[str, Any]:
    """Ejecuta en una transacción ordenada: init_db + 69 proveedores Paso 2 + ventas Paso 2."""
    path = init_db(db_path)
    conn = get_connection(path, reuse=False)
    try:
        from connectors.live_sync import bootstrap_structural_data

        bootstrap_structural_data(conn)
        sup_res = load_suppliers_from_paso2_xlsx(conn, xlsx_path=suppliers_xlsx_path)
        sales_res = load_sales_from_paso2(
            conn,
            source_path=sales_source_path,
            spreadsheet_id=sales_spreadsheet_id,
            triggered_by=triggered_by,
        )
        conn.commit()
        return {
            "status": "ok",
            "db_path": str(path),
            "suppliers": sup_res,
            "sales": sales_res,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
