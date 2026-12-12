"""Servicios de exportación e importación de Excel (.xlsx) para Panel Maestro CREATA.

- Exportación del Panel Maestro con miniaturas embebidas en memoria (foto de producto
  y foto de tela/acabado desde URLs de GitHub o streams de solo lectura), sin crear
  archivos temporales ni copiar fotos en disco.
- Exportación de Bitácora inalterable a Excel y CSV.
- Importación masiva de datos maestros desde Excel (.xlsx) en memoria.
"""

from __future__ import annotations

import csv
import io
import unicodedata
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import openpyxl
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from PIL import Image as PILImage


THUMB_SIZE = (54, 54)
FETCH_TIMEOUT_SECONDS = 6
MAX_PHOTO_WORKERS = 8

SEMAPHORE_FILLS = {
    "red": PatternFill("solid", fgColor="FEE2E2"),
    "amber": PatternFill("solid", fgColor="FEF3C7"),
    "green": PatternFill("solid", fgColor="DCFCE7"),
    "gray": PatternFill("solid", fgColor="F1F5F9"),
}

SEMAPHORE_FONTS = {
    "red": Font(name="Calibri", size=10, bold=True, color="991B1B"),
    "amber": Font(name="Calibri", size=10, bold=True, color="92400E"),
    "green": Font(name="Calibri", size=10, bold=True, color="166534"),
    "gray": Font(name="Calibri", size=10, bold=False, color="475569"),
}

HEADER_FILL = PatternFill("solid", fgColor="1E293B")
HEADER_FONT = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
SUBHEADER_FILL = PatternFill("solid", fgColor="F8FAFC")
BODY_FONT = Font(name="Calibri", size=10, color="0F172A")
THIN_BORDER = Border(
    left=Side(style="thin", color="E2E8F0"),
    right=Side(style="thin", color="E2E8F0"),
    top=Side(style="thin", color="E2E8F0"),
    bottom=Side(style="thin", color="E2E8F0"),
)


def _normalize_header(text: Any) -> str:
    raw = str(text or "").strip().lower()
    normalized = unicodedata.normalize("NFD", raw)
    stripped = "".join(ch for ch in normalized if unicodedata.category(ch) != "Mn")
    for ch in (" ", "-", "/", ".", "(", ")", "%"):
        stripped = stripped.replace(ch, "_")
    while "__" in stripped:
        stripped = stripped.replace("__", "_")
    return stripped.strip("_")


def _fetch_thumbnail_png(
    url: Optional[str],
    local_photo_resolver: Optional[Callable[[str], Optional[bytes]]] = None,
) -> Optional[bytes]:
    """Descarga o lee una imagen en memoria y devuelve bytes PNG redimensionados.

    Nunca escribe archivos en disco.
    """
    if not url:
        return None
    raw_bytes: Optional[bytes] = None
    try:
        if url.startswith(("http://", "https://")):
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "CREATA-PanelMaestro/1.0"},
            )
            with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT_SECONDS) as resp:
                raw_bytes = resp.read()
        elif local_photo_resolver is not None:
            raw_bytes = local_photo_resolver(url)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None

    if not raw_bytes:
        return None

    try:
        with PILImage.open(io.BytesIO(raw_bytes)) as img:
            img = img.convert("RGBA")
            # Fondo blanco limpio para transparencias
            bg = PILImage.new("RGB", THUMB_SIZE, (255, 255, 255))
            img.thumbnail(THUMB_SIZE, PILImage.Resampling.LANCZOS)
            offset = (
                (THUMB_SIZE[0] - img.width) // 2,
                (THUMB_SIZE[1] - img.height) // 2,
            )
            bg.paste(img, offset, mask=img.split()[3] if img.mode == "RGBA" else None)
            out = io.BytesIO()
            bg.save(out, format="PNG", optimize=True)
            return out.getvalue()
    except Exception:
        return None


def _prefetch_thumbnails(
    urls: Iterable[Optional[str]],
    local_photo_resolver: Optional[Callable[[str], Optional[bytes]]] = None,
) -> Dict[str, bytes]:
    unique_urls = sorted({u for u in urls if u})
    if not unique_urls:
        return {}
    results: Dict[str, bytes] = {}
    with ThreadPoolExecutor(max_workers=MAX_PHOTO_WORKERS) as pool:
        future_map = {
            pool.submit(_fetch_thumbnail_png, url, local_photo_resolver): url
            for url in unique_urls
        }
        for fut in as_completed(future_map):
            url = future_map[fut]
            try:
                png = fut.result()
                if png:
                    results[url] = png
            except Exception:
                continue
    return results


SEMAPHORE_COLOR_ALIASES = {
    "rojo": "red",
    "red": "red",
    "ámbar": "amber",
    "ambar": "amber",
    "amber": "amber",
    "verde": "green",
    "green": "green",
    "gris": "gray",
    "gray": "gray",
}


def _format_cell_value(row: Dict[str, Any], col_key: str) -> Any:
    val = row.get(col_key)
    if col_key == "semaphore" and isinstance(val, dict):
        return val.get("label") or val.get("color") or ""
    if col_key == "days_without_display":
        if val is None:
            return "—"
        return int(round(float(val)))
    if col_key == "unexhibited_money_stopped":
        if row.get("days_without_display") is None or val is None:
            return "—"
        return float(val)
    if col_key == "sales_6m" and isinstance(val, list):
        return " | ".join(
            f"{m.get('month', '')}: {m.get('units', 0)}" for m in val
        )
    if isinstance(val, bool):
        return "Sí" if val else "No"
    if isinstance(val, (list, dict)):
        if isinstance(val, list):
            return ", ".join(str(x) for x in val)
        return ", ".join(f"{k}: {v}" for k, v in val.items())
    return val


def export_panel_to_excel(
    rows: List[Dict[str, Any]],
    columns: List[Dict[str, Any]],
    include_photos: bool = True,
    title: str = "Panel Maestro CREATA",
    local_photo_resolver: Optional[Callable[[str], Optional[bytes]]] = None,
) -> io.BytesIO:
    """Genera un archivo .xlsx en memoria con miniaturas de producto y tela/acabado."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Panel Maestro"
    ws.views.sheetView[0].showGridLines = True

    # Filtramos columnas de foto si las vamos a renderizar embebidas en A y B
    data_columns = [
        c for c in columns
        if c.get("key") not in ("photo_product_url", "photo_finish_url", "photos")
    ]

    photo_cache: Dict[str, bytes] = {}
    if include_photos and rows:
        urls: List[Optional[str]] = []
        for r in rows:
            urls.append(r.get("photo_product_url"))
            urls.append(r.get("photo_finish_url"))
        photo_cache = _prefetch_thumbnails(urls, local_photo_resolver=local_photo_resolver)

    # Fila 1: encabezados
    col_offset = 1
    if include_photos:
        for idx, label in enumerate(("Foto producto", "Foto tela / acabado"), start=1):
            cell = ws.cell(row=1, column=idx, value=label)
            cell.fill = HEADER_FILL
            cell.font = HEADER_FONT
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = THIN_BORDER
            ws.column_dimensions[get_column_letter(idx)].width = 11
        col_offset = 3

    for idx, col in enumerate(data_columns, start=col_offset):
        cell = ws.cell(row=1, column=idx, value=col.get("label") or col.get("key"))
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = THIN_BORDER
        col_type = col.get("type", "text")
        width = 14
        if col.get("key") in ("name", "analysis_short", "why_replenish", "why_discount"):
            width = 30
        elif col.get("key") in ("days_without_display", "unexhibited_money_stopped"):
            width = 20
        elif col.get("key") in ("sku", "model", "category", "subcategory", "supplier_name"):
            width = 18
        elif col_type in ("currency", "percent", "number"):
            width = 15
        ws.column_dimensions[get_column_letter(idx)].width = width

    ws.row_dimensions[1].height = 28

    # Filas de datos
    for row_idx, row in enumerate(rows, start=2):
        if include_photos:
            ws.row_dimensions[row_idx].height = 46
            for photo_col, url_key in ((1, "photo_product_url"), (2, "photo_finish_url")):
                pcell = ws.cell(row=row_idx, column=photo_col, value="")
                pcell.border = THIN_BORDER
                url = row.get(url_key)
                png_bytes = photo_cache.get(url) if url else None
                if png_bytes:
                    img_stream = io.BytesIO(png_bytes)
                    xl_img = XLImage(img_stream)
                    xl_img.width = THUMB_SIZE[0]
                    xl_img.height = THUMB_SIZE[1]
                    anchor = f"{get_column_letter(photo_col)}{row_idx}"
                    ws.add_image(xl_img, anchor)
                else:
                    pcell.value = "Sin foto"
                    pcell.font = Font(name="Calibri", size=8, color="94A3B8")
                    pcell.alignment = Alignment(horizontal="center", vertical="center")
        else:
            ws.row_dimensions[row_idx].height = 22

        sem_color = None
        if isinstance(row.get("semaphore"), dict):
            sem_color = SEMAPHORE_COLOR_ALIASES.get(str(row["semaphore"].get("color") or "").lower())
        unexh_color = SEMAPHORE_COLOR_ALIASES.get(
            str(row.get("unexhibited_color") or (row.get("unexhibited_semaphore") or {}).get("color") or "").lower()
        )

        for idx, col in enumerate(data_columns, start=col_offset):
            key = col.get("key", "")
            col_type = col.get("type", "text")
            val = _format_cell_value(row, key)
            cell = ws.cell(row=row_idx, column=idx, value=val)
            cell.font = BODY_FONT
            cell.border = THIN_BORDER

            if col_type == "currency" and isinstance(val, (int, float)):
                cell.number_format = "$#,##0.00"
                cell.alignment = Alignment(horizontal="right", vertical="center")
            elif col_type == "percent" and isinstance(val, (int, float)):
                # Los porcentajes vienen en escala 0-100 en JSON; Excel usa 0-1 para %
                cell.value = val / 100.0 if abs(val) > 1.0 or key.endswith("_pct") else val
                cell.number_format = "0.0%"
                cell.alignment = Alignment(horizontal="right", vertical="center")
            elif col_type == "number" and isinstance(val, (int, float)):
                cell.number_format = "#,##0.0" if isinstance(val, float) and not val.is_integer() else "#,##0"
                cell.alignment = Alignment(horizontal="right", vertical="center")
            else:
                cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)

            if key == "semaphore" and sem_color in SEMAPHORE_FILLS:
                cell.fill = SEMAPHORE_FILLS[sem_color]
                cell.font = SEMAPHORE_FONTS[sem_color]
                cell.alignment = Alignment(horizontal="center", vertical="center")
            elif key == "days_without_display" and row.get("days_without_display") is not None and unexh_color in SEMAPHORE_FILLS:
                cell.fill = SEMAPHORE_FILLS[unexh_color]
                cell.font = SEMAPHORE_FONTS[unexh_color]

    # Inmovilizar encabezado y bloque izquierdo (fotos + clave + nombre)
    freeze_col = "E2" if include_photos else "C2"
    ws.freeze_panes = freeze_col
    last_col_letter = get_column_letter(max(1, col_offset + len(data_columns) - 1))
    ws.auto_filter.ref = f"A1:{last_col_letter}{max(1, len(rows) + 1)}"

    # Hoja de metadata
    meta = wb.create_sheet("Información")
    meta["A1"] = "Reporte"
    meta["B1"] = title
    meta["A2"] = "Total de productos exportados"
    meta["B2"] = len(rows)
    meta["A3"] = "Nota monetaria"
    meta["B3"] = "Todos los montos en pesos mexicanos (MXN) sin IVA."
    meta.column_dimensions["A"].width = 28
    meta.column_dimensions["B"].width = 56

    output = io.BytesIO()
    wb.save(output)
    wb.close()
    output.seek(0)
    return output


def export_audit_log_to_excel(records: List[Dict[str, Any]]) -> io.BytesIO:
    """Exporta la bitácora inalterable a Excel en memoria."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Bitácora"

    headers = [
        ("id", "ID"),
        ("created_at", "Fecha y hora"),
        ("username", "Usuario"),
        ("role", "Rol"),
        ("acted_as_delegate_for", "En suplencia de"),
        ("entity_type", "Entidad"),
        ("entity_id", "ID Entidad"),
        ("sku", "Clave producto"),
        ("field", "Campo"),
        ("old_value", "Valor anterior"),
        ("new_value", "Valor nuevo"),
        ("reason", "Motivo"),
        ("action_type", "Acción"),
    ]
    for col_idx, (_, label) in enumerate(headers, start=1):
        c = ws.cell(row=1, column=col_idx, value=label)
        c.fill = HEADER_FILL
        c.font = HEADER_FONT
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = THIN_BORDER
        ws.column_dimensions[get_column_letter(col_idx)].width = 20

    for row_idx, rec in enumerate(records, start=2):
        for col_idx, (key, _) in enumerate(headers, start=1):
            c = ws.cell(row=row_idx, column=col_idx, value=rec.get(key, ""))
            c.font = BODY_FONT
            c.border = THIN_BORDER
            c.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(1, len(records) + 1)}"

    output = io.BytesIO()
    wb.save(output)
    wb.close()
    output.seek(0)
    return output


def export_audit_log_to_csv(records: List[Dict[str, Any]]) -> str:
    """Exporta la bitácora inalterable a CSV UTF-8 con BOM para Excel en español."""
    fieldnames = [
        "id",
        "created_at",
        "username",
        "role",
        "acted_as_delegate_for",
        "entity_type",
        "entity_id",
        "sku",
        "field",
        "old_value",
        "new_value",
        "reason",
        "action_type",
    ]
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for rec in records:
        writer.writerow({k: rec.get(k, "") for k in fieldnames})
    return "\ufeff" + buf.getvalue()


MASTER_IMPORT_ALIASES: Dict[str, str] = {
    "sku": "sku",
    "clave": "sku",
    "codigo": "sku",
    "clave_producto": "sku",
    "name": "name",
    "nombre": "name",
    "producto": "name",
    "descripcion": "name",
    "model": "model",
    "modelo": "model",
    "category": "category",
    "categoria": "category",
    "subcategory": "subcategory",
    "subcategoria": "subcategory",
    "subcategoria_top": "subcategory",
    "supplier": "supplier_name",
    "supplier_name": "supplier_name",
    "proveedor": "supplier_name",
    "status": "status",
    "estatus": "status",
    "format": "format",
    "formato": "format",
    "city": "city",
    "ciudad": "city",
    "list_price": "list_price",
    "precio_lista": "list_price",
    "precio": "list_price",
    "precio_sin_iva": "list_price",
    "supplier_cost": "supplier_cost",
    "costo_proveedor": "supplier_cost",
    "costo": "supplier_cost",
    "costo_sin_iva": "supplier_cost",
    "cbm": "cbm",
    "volumen_cbm": "cbm",
    "volumen": "cbm",
    "lead_time_days": "lead_time_days",
    "dias_produccion": "lead_time_days",
    "tiempo_produccion": "lead_time_days",
    "tiempo_entrega": "lead_time_days",
    "min_order_qty": "min_order_qty",
    "minimo_compra": "min_order_qty",
    "minimo": "min_order_qty",
    "order_multiple": "order_multiple",
    "multiplo_compra": "order_multiple",
    "multiplo": "order_multiple",
    "payment_terms": "payment_terms",
    "condicion_pago": "payment_terms",
    "is_set": "is_set",
    "es_set": "is_set",
    "set_code": "set_code",
    "clave_set": "set_code",
    "replaces_sku": "replaces_sku",
    "sustituye_a": "replaces_sku",
    "material": "material",
    "color": "color",
    "finish": "finish",
    "acabado": "finish",
    "tela": "finish",
}

NUMERIC_FLOAT_FIELDS = {"list_price", "supplier_cost", "cbm"}
NUMERIC_INT_FIELDS = {"lead_time_days", "min_order_qty", "order_multiple"}


def parse_master_data_excel(file_bytes: bytes) -> Dict[str, Any]:
    """Lee un archivo Excel (.xlsx) de carga masiva en memoria y valida filas."""
    wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True, read_only=True)
    ws = wb.active
    rows_iter = ws.iter_rows(values_only=True)

    try:
        raw_headers = next(rows_iter)
    except StopIteration:
        return {"rows": [], "errors": [{"row": 1, "error": "El archivo Excel está vacío."}], "headers_found": []}

    header_map: Dict[int, str] = {}
    headers_found: List[str] = []
    for idx, h in enumerate(raw_headers):
        norm = _normalize_header(h)
        if not norm:
            continue
        canonical = MASTER_IMPORT_ALIASES.get(norm)
        if canonical:
            header_map[idx] = canonical
            headers_found.append(canonical)

    if "sku" not in header_map.values():
        return {
            "rows": [],
            "errors": [{"row": 1, "error": "Falta la columna obligatoria 'Clave' (o 'SKU')."}],
            "headers_found": headers_found,
        }

    parsed_rows: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []

    for row_num, raw_row in enumerate(rows_iter, start=2):
        if raw_row is None or all(v is None or str(v).strip() == "" for v in raw_row):
            continue
        item: Dict[str, Any] = {"_row_num": row_num}
        row_errors: List[str] = []

        for idx, canonical in header_map.items():
            val = raw_row[idx] if idx < len(raw_row) else None
            if val is None or str(val).strip() == "":
                continue
            if canonical in NUMERIC_FLOAT_FIELDS:
                try:
                    num = float(str(val).replace("$", "").replace(",", "").strip())
                    if num < 0:
                        row_errors.append(f"{canonical} no puede ser negativo")
                    else:
                        item[canonical] = num
                except ValueError:
                    row_errors.append(f"{canonical} no es un número válido ({val})")
            elif canonical in NUMERIC_INT_FIELDS:
                try:
                    num_i = int(round(float(str(val).replace(",", "").strip())))
                    if num_i < 0:
                        row_errors.append(f"{canonical} no puede ser negativo")
                    else:
                        item[canonical] = num_i
                except ValueError:
                    row_errors.append(f"{canonical} no es un entero válido ({val})")
            elif canonical == "is_set":
                sval = _normalize_header(val)
                item[canonical] = sval in ("si", "1", "true", "verdadero", "yes")
            else:
                item[canonical] = str(val).strip()

        if not item.get("sku"):
            row_errors.append("Clave vacía")

        if row_errors:
            errors.append({"row": row_num, "sku": item.get("sku", ""), "error": "; ".join(row_errors)})
        else:
            parsed_rows.append(item)

    wb.close()
    return {
        "rows": parsed_rows,
        "errors": errors,
        "headers_found": sorted(set(headers_found)),
    }
