"""Lectura tolerante (100% en memoria) del archivo PEDIDO DE STOCK (.xlsx / .csv).

Solo extrae, por renglón, la clave (Clave/SKU) y el texto Modelo con las siglas de exhibición
maestra. La conversión a estatus / formato / Top fijado a mano se hace con
`parse_modelo_siglas` (Prompt Maestro Sec. 18). Este módulo no toca la BD ni el disco.
"""

from __future__ import annotations

import csv
import io
import re
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

import openpyxl

from connectors.smuebleria_readonly import parse_modelo_siglas

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
ALLOWED_EXTENSIONS = (".xlsx", ".csv")
HEADER_SCAN_ROWS = 20

# Encabezados reconocidos (normalizados: minúsculas, sin acentos, solo letras/números/espacios)
SKU_HEADERS = (
    "clave",
    "sku",
    "clave producto",
    "clave de producto",
    "clave articulo",
    "clave de articulo",
    "codigo",
    "codigo producto",
    "codigo de producto",
)
MODEL_HEADERS = (
    "modelo",
    "siglas",
    "siglas exhibicion",
    "siglas de exhibicion",
    "exhibicion maestra",
    "exhibicion",
    "modelo siglas",
)


class StockOrderFileError(ValueError):
    """Archivo inválido o sin las columnas requeridas."""


def _norm_header(text: Any) -> str:
    raw = str(text or "").strip().lower()
    decomposed = unicodedata.normalize("NFD", raw)
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    stripped = re.sub(r"[^a-z0-9]+", " ", stripped)
    return " ".join(stripped.split())


def _find_col(headers: List[str], candidates: Tuple[str, ...]) -> Optional[int]:
    # 1. coincidencia exacta con prioridad por orden de candidatos
    for cand in candidates:
        if cand in headers:
            return headers.index(cand)
    # 2. el encabezado empieza con el candidato (p. ej. "modelo (siglas)")
    for cand in candidates:
        for idx, h in enumerate(headers):
            if h and h.startswith(cand + " "):
                return idx
    return None


def _locate_header(rows: List[List[Any]]) -> Tuple[int, int, int]:
    for ridx, row in enumerate(rows[:HEADER_SCAN_ROWS]):
        headers = [_norm_header(c) for c in row]
        sku_idx = _find_col(headers, SKU_HEADERS)
        mod_idx = _find_col(headers, MODEL_HEADERS)
        if sku_idx is not None and mod_idx is not None and sku_idx != mod_idx:
            return ridx, sku_idx, mod_idx
    raise StockOrderFileError(
        "No se encontraron las columnas Clave/SKU y Modelo (siglas de exhibición maestra) en el archivo."
    )


def _read_xlsx_rows(file_bytes: bytes) -> List[List[Any]]:
    try:
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001
        raise StockOrderFileError("El archivo no es un Excel (.xlsx) válido.") from exc
    try:
        best: Optional[List[List[Any]]] = None
        for ws in wb.worksheets:
            rows = [list(r) for r in ws.iter_rows(values_only=True)]
            try:
                _locate_header(rows)
            except StockOrderFileError:
                if best is None:
                    best = rows
                continue
            return rows
        if best is None:
            raise StockOrderFileError("El archivo Excel no contiene hojas con datos.")
        return best
    finally:
        wb.close()


def _read_csv_rows(file_bytes: bytes) -> List[List[Any]]:
    text = None
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = file_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise StockOrderFileError("No se pudo leer el archivo CSV.")
    sample = text[:4096]
    delimiter = ","
    try:
        delimiter = csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
    except csv.Error:
        first = sample.splitlines()[0] if sample.splitlines() else ""
        delimiter = max(",;\t|", key=lambda d: first.count(d))
    return [list(r) for r in csv.reader(io.StringIO(text), delimiter=delimiter)]


def parse_stock_order_file(filename: str, file_bytes: bytes) -> Dict[str, Any]:
    """Devuelve `{rows: [{row, sku, raw_model, parsed}], rows_read, skipped_blank}`.

    `parsed` es el resultado de `parse_modelo_siglas`; si la sigla no se reconoce
    (`sigla_detected` falso y sin T1) el renglón se marca `recognized = False`.
    """
    name = (filename or "").strip().lower()
    if not name.endswith(ALLOWED_EXTENSIONS):
        raise StockOrderFileError("Solo se aceptan archivos .xlsx o .csv.")
    if not file_bytes:
        raise StockOrderFileError("El archivo está vacío.")
    if len(file_bytes) > MAX_UPLOAD_BYTES:
        raise StockOrderFileError("El archivo supera el límite de 10 MB.")

    raw_rows = _read_xlsx_rows(file_bytes) if name.endswith(".xlsx") else _read_csv_rows(file_bytes)
    header_idx, sku_col, model_col = _locate_header(raw_rows)

    out: List[Dict[str, Any]] = []
    blank = 0
    for offset, row in enumerate(raw_rows[header_idx + 1 :], start=header_idx + 2):
        sku_raw = row[sku_col] if sku_col < len(row) else None
        sku = str(sku_raw).strip() if sku_raw is not None else ""
        if isinstance(sku_raw, float) and sku_raw.is_integer():
            sku = str(int(sku_raw))
        if not sku:
            blank += 1
            continue
        mod_raw = row[model_col] if model_col < len(row) else None
        raw_model = " ".join(str(mod_raw).split()) if mod_raw is not None else ""
        parsed = parse_modelo_siglas(raw_model)
        recognized = bool(parsed.get("sigla_detected")) or parsed.get("is_top_manual") == 1
        out.append(
            {
                "row": offset,
                "sku": sku,
                "raw_model": raw_model,
                "parsed": parsed,
                "recognized": recognized,
            }
        )
    return {"rows": out, "rows_read": len(out), "skipped_blank": blank}
