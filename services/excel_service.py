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
import ipaddress
import socket
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, Iterable, List, Optional

import openpyxl
from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from PIL import Image as PILImage


THUMB_SIZE = (54, 54)
FETCH_TIMEOUT_SECONDS = 6
MAX_PHOTO_WORKERS = 8
MAX_IMAGE_DOWNLOAD_BYTES = 8 * 1024 * 1024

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


def _is_public_ip(ip_str: str) -> bool:
    """Devuelve True únicamente si la IP es globalmente enrutable (bloquea privadas/loopback/link-local/reservadas)."""
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    return bool(
        ip_obj.is_global
        and not ip_obj.is_private
        and not ip_obj.is_loopback
        and not ip_obj.is_link_local
        and not ip_obj.is_multicast
        and not ip_obj.is_reserved
        and not ip_obj.is_unspecified
    )


def _is_safe_public_http_url(url: str) -> bool:
    """Valida esquema http(s) y asegura que el host resuelva solo a IPs públicas (protección SSRF)."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return False
    if parsed.username or parsed.password:
        return False
    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        return False
    if hostname in ("localhost", "localhost.localdomain") or hostname.endswith(
        (".localhost", ".local", ".internal")
    ):
        return False
    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        try:
            infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
        except OSError:
            return False
        if not infos:
            return False
        for info in infos:
            addr = info[4][0]
            if not _is_public_ip(addr):
                return False
        return True
    else:
        return _is_public_ip(hostname)


class _SafePublicRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Impide redirecciones HTTP hacia esquemas no permitidos o IPs privadas/internas."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if not _is_safe_public_http_url(resolved):
            raise urllib.error.URLError("Redirección bloqueada por política de red segura.")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _fetch_thumbnail_png(
    url: Optional[str],
    local_photo_resolver: Optional[Callable[[str], Optional[bytes]]] = None,
) -> Optional[bytes]:
    """Descarga o lee una imagen en memoria y devuelve bytes PNG redimensionados.

    Nunca escribe archivos en disco.
    """
    if not url or not isinstance(url, str):
        return None
    raw_bytes: Optional[bytes] = None
    try:
        parsed_scheme = urllib.parse.urlsplit(url).scheme.lower()
        if parsed_scheme in ("http", "https"):
            if not _is_safe_public_http_url(url):
                return None
            opener = urllib.request.build_opener(_SafePublicRedirectHandler())
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "CREATA-PanelMaestro/1.0"},
            )
            with opener.open(req, timeout=FETCH_TIMEOUT_SECONDS) as resp:
                cl_hdr = resp.headers.get("Content-Length")
                if cl_hdr:
                    try:
                        if int(cl_hdr) > MAX_IMAGE_DOWNLOAD_BYTES:
                            return None
                    except ValueError:
                        pass
                chunk = resp.read(MAX_IMAGE_DOWNLOAD_BYTES + 1)
                if len(chunk) > MAX_IMAGE_DOWNLOAD_BYTES:
                    return None
                raw_bytes = chunk
        elif not parsed_scheme and local_photo_resolver is not None:
            raw_bytes = local_photo_resolver(url)
        else:
            return None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None

    if not raw_bytes or len(raw_bytes) > MAX_IMAGE_DOWNLOAD_BYTES:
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


_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _sanitize_csv_cell(value: Any) -> Any:
    """Neutraliza CSV/Excel formula injection prefijando apóstrofe en valores peligrosos."""
    if value is None:
        return ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    text = str(value)
    if not text:
        return text
    stripped = text.lstrip(" \t\r\n")
    if text[0] in _CSV_FORMULA_PREFIXES or (stripped and stripped[0] in ("=", "+", "-", "@")):
        return "'" + text
    return text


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
        writer.writerow({k: _sanitize_csv_cell(rec.get(k, "")) for k in fieldnames})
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


# ---------------------------------------------------------------------------
# Exportaciones Excel DOC 5 (Complemento 28 dic 2026 — Sec. 9)
# ---------------------------------------------------------------------------

_INVALID_SHEET_CHARS = set('\\/?*[]:')
_SECTION_FILL = PatternFill("solid", fgColor="E2E8F0")
_SECTION_FONT = Font(name="Calibri", size=11, bold=True, color="0F172A")


def _sanitize_excel_cell(value: Any) -> Any:
    """Neutraliza formula injection en cadenas de texto para Excel conservando números nativos."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Sí" if value else "No"
    if isinstance(value, (int, float)):
        return value
    return _sanitize_csv_cell(value)


def _safe_sheet_title(raw_title: str, used_titles: set[str]) -> str:
    cleaned = "".join(" " if ch in _INVALID_SHEET_CHARS else ch for ch in str(raw_title or "Hoja")).strip()
    cleaned = " ".join(cleaned.split()) or "Hoja"
    base = cleaned[:31]
    if base not in used_titles:
        used_titles.add(base)
        return base
    for idx in range(2, 100):
        suffix = f" ({idx})"
        cand = base[: 31 - len(suffix)] + suffix
        if cand not in used_titles:
            used_titles.add(cand)
            return cand
    fallback = f"Hoja_{len(used_titles) + 1}"[:31]
    used_titles.add(fallback)
    return fallback


def _write_styled_table(
    ws,
    headers: List[str],
    rows: List[List[Any]],
    *,
    start_row: int = 1,
    section_title: Optional[str] = None,
    num_formats: Optional[Dict[int, str]] = None,
) -> int:
    """Escribe una tabla estilizada y segura en `ws` y devuelve la siguiente fila libre."""
    cur_row = start_row
    if section_title:
        title_cell = ws.cell(row=cur_row, column=1, value=_sanitize_excel_cell(section_title))
        title_cell.font = _SECTION_FONT
        title_cell.fill = _SECTION_FILL
        for ci in range(2, len(headers) + 1):
            ws.cell(row=cur_row, column=ci).fill = _SECTION_FILL
        cur_row += 1

    header_row = cur_row
    for ci, title in enumerate(headers, start=1):
        c = ws.cell(row=header_row, column=ci, value=_sanitize_excel_cell(title))
        c.fill = HEADER_FILL
        c.font = HEADER_FONT
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = THIN_BORDER
    ws.row_dimensions[header_row].height = 24
    cur_row += 1

    for row_vals in rows:
        for ci, raw_val in enumerate(row_vals, start=1):
            val = _sanitize_excel_cell(raw_val)
            c = ws.cell(row=cur_row, column=ci, value=val)
            c.font = BODY_FONT
            c.border = THIN_BORDER
            if isinstance(val, (int, float)):
                c.alignment = Alignment(horizontal="right", vertical="center")
                if num_formats and ci in num_formats:
                    c.number_format = num_formats[ci]
            else:
                c.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
        cur_row += 1

    if start_row == 1 and not section_title:
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = f"A1:{get_column_letter(max(1, len(headers)))}{max(1, cur_row - 1)}"

    for ci, title in enumerate(headers, start=1):
        col_letter = get_column_letter(ci)
        max_len = len(str(title))
        for r_vals in rows[:200]:
            if ci - 1 < len(r_vals):
                max_len = max(max_len, min(48, len(str(r_vals[ci - 1] or ""))))
        prev_w = ws.column_dimensions[col_letter].width or 0
        ws.column_dimensions[col_letter].width = max(prev_w, min(48, max(12, max_len + 3)))

    return cur_row


def export_doc5_redistribution_plan_to_excel(
    doc5_bundle: Dict[str, Any],
    *,
    stores: List[Dict[str, Any]],
    winners_by_store: Optional[Dict[Any, List[Dict[str, Any]]]] = None,
    hide_financials: bool = False,
    own_store_id: Optional[int] = None,
) -> io.BytesIO:
    """Genera el libro Excel 'Plan de redistribución' DOC 5 Sec. 9 en memoria (sin disco).

    Hojas exactas:
    - `Resumen`
    - Una hoja por tienda (filtrada a `own_store_id` si aplica)
    - `Almacén sin exhibir`
    - `Órdenes sin coherencia`
    - `Ganadores por tienda`
    - `Fuera del análisis`
    - `Kit de camas`
    - `Display protegido`
    """
    wb = openpyxl.Workbook()
    used_titles: set[str] = set()

    red = doc5_bundle.get("doc5_redistribution") or {}
    disc = doc5_bundle.get("doc5_discounts") or {}
    prot = doc5_bundle.get("protected_display") or {}
    qval = doc5_bundle.get("quarterly_threshold_validation") or {}
    as_of_str = str(doc5_bundle.get("as_of") or "")

    scoped_stores = [
        s for s in stores if own_store_id is None or int(s["id"]) == int(own_store_id)
    ]
    slow_by_store_raw = red.get("slow_by_store") or {}
    enter_exit_all = red.get("enter_exit_pairs") or []

    def _get_store_slow(sid: int) -> List[Dict[str, Any]]:
        return list(slow_by_store_raw.get(sid) or slow_by_store_raw.get(str(sid)) or [])

    unex_rows = [
        r
        for r in (red.get("unexhibited_warehouse") or [])
        if own_store_id is None or r.get("ideal_store_id") in (None, int(own_store_id))
    ]
    incoherent_rows = list(red.get("incoherent_orders") or [])
    out_of_analysis_rows = list(disc.get("out_of_analysis") or [])
    kit_board_rows = [
        r
        for r in (doc5_bundle.get("bed_kit_board") or prot.get("bed_kit_board") or [])
        if own_store_id is None or int(r.get("store_id") or -1) == int(own_store_id)
    ]
    kit_transfer_rows = [
        r
        for r in (doc5_bundle.get("kit_transfer_suggestions") or prot.get("kit_transfer_suggestions") or [])
        if own_store_id is None
        or r.get("to_store_id") == int(own_store_id)
        or r.get("from_store_id") == int(own_store_id)
    ]
    display_prot_rows = [
        r
        for r in (doc5_bundle.get("display_protected") or prot.get("display_protected") or [])
        if own_store_id is None or int(r.get("store_id") or -1) == int(own_store_id)
    ]

    # 1. Hoja: Resumen
    ws_res = wb.active
    ws_res.title = _safe_sheet_title("Resumen", used_titles)
    total_slow_scoped = sum(len(_get_store_slow(int(s["id"]))) for s in scoped_stores)
    pairs_scoped = [
        p for p in enter_exit_all if own_store_id is None or int(p.get("store_id") or -1) == int(own_store_id)
    ]
    prot_sum = prot.get("summary") or {}
    summary_rows: List[List[Any]] = [
        ["Fecha de corte", as_of_str],
        ["Productos evaluados", int((disc.get("summary") or {}).get("total_evaluated", 0))],
        ["Lentos en tienda (filas)", total_slow_scoped],
        ["Emparejamientos ENTRA / SALE", len(pairs_scoped)],
        ["Almacén sin exhibir", len(unex_rows)],
        ["Órdenes sin coherencia", len(incoherent_rows)],
        ["Fuera del análisis", len(out_of_analysis_rows)],
        ["Camas exhibidas (red)" if own_store_id is None else "Camas exhibidas (tienda)",
         sum(int(r.get("beds_exhibited") or 0) for r in kit_board_rows) // max(1, len({r.get("kit_component") for r in kit_board_rows}) or 1)
         if own_store_id is not None else int(prot_sum.get("total_beds_exhibited", 0))],
        ["Filas display protegido", len(display_prot_rows)],
        ["Piezas display protegido", sum(int(r.get("protected_qty") or 0) for r in display_prot_rows)],
        ["Faltantes kit de camas", sum(int(r.get("shortage_qty") or 0) for r in kit_board_rows)],
        ["Sugerencias reposición kit", len(kit_transfer_rows)],
    ]
    if not hide_financials:
        summary_rows.append(["Costo total OCs sin coherencia (MXN)", round(sum(float(o.get("open_po_cost") or 0.0) for o in incoherent_rows), 2)])
    next_row = _write_styled_table(ws_res, ["Indicador", "Valor"], summary_rows, start_row=1)

    # Grupos de almacén sin exhibir
    grp_counts: Dict[str, int] = {}
    for r in unex_rows:
        gl = str(r.get("group_label") or "Sin grupo")
        grp_counts[gl] = grp_counts.get(gl, 0) + 1
    if grp_counts:
        next_row = _write_styled_table(
            ws_res,
            ["Grupo almacén sin exhibir", "Productos"],
            [[k, v] for k, v in grp_counts.items()],
            start_row=next_row + 1,
            section_title="Desglose almacén sin exhibir",
        )

    # Validación trimestral de plazos (solo lectura)
    by_fam = qval.get("by_family") or {}
    if by_fam:
        q_rows: List[List[Any]] = []
        for fam_key, fam_data in by_fam.items():
            pbd = fam_data.get("first_sale_pct_by_day") or {}
            q_rows.append(
                [
                    fam_key,
                    int(fam_data.get("current_slow_days") or 0),
                    int(fam_data.get("cohort_size") or 0),
                    float(pbd.get("d30_pct") or 0.0),
                    float(pbd.get("d60_pct") or 0.0),
                    float(pbd.get("d90_pct") or 0.0),
                    float(pbd.get("d120_pct") or 0.0),
                    float(pbd.get("d150_pct") or 0.0),
                    float(pbd.get("d180_pct") or 0.0),
                    float(pbd.get("d240_pct") or 0.0),
                    int(fam_data.get("reached_threshold_unsold_count") or 0),
                    float(fam_data.get("sold_in_next_90d_pct") or 0.0),
                ]
            )
        _write_styled_table(
            ws_res,
            [
                "Familia",
                "Plazo actual (días)",
                "Cohorte (>240d)",
                "1ª venta ≤30d (%)",
                "≤60d (%)",
                "≤90d (%)",
                "≤120d (%)",
                "≤150d (%)",
                "≤180d (%)",
                "≤240d (%)",
                "Llegaron sin venta al plazo",
                "Vendieron en +90d (%)",
            ],
            q_rows,
            start_row=next_row + 1,
            section_title="Validación trimestral de plazos (solo lectura)",
        )

    # 2. Una hoja por tienda
    for st in scoped_stores:
        sid = int(st["id"])
        ws_st = wb.create_sheet(title=_safe_sheet_title(st.get("name") or st.get("code") or f"Tienda {sid}", used_titles))
        slow_rows = _get_store_slow(sid)
        st_headers = [
            "Clave",
            "Producto",
            "Modelo",
            "Categoría",
            "Categoría CREATA",
            "Familia",
            "Piezas",
        ]
        if not hide_financials:
            st_headers.append("Valor costo (MXN)")
        st_headers.extend(
            [
                "Días sin venta",
                "Ventas tienda 12m",
                "Venta mensual ajustada",
                "Regla",
                "Acción",
                "Tienda destino",
                "Descuento sugerido (%)",
                "Libera espacio",
                "Explicación",
            ]
        )
        st_table: List[List[Any]] = []
        for r in slow_rows:
            row_vals: List[Any] = [
                r.get("sku") or "",
                r.get("name") or "",
                r.get("model_name") or "",
                r.get("category") or "",
                r.get("creata_category") or "",
                r.get("family") or "",
                int(r.get("pieces") or 0),
            ]
            if not hide_financials:
                row_vals.append(round(float(r.get("cost_value") or 0.0), 2))
            row_vals.extend(
                [
                    int(r.get("days_no_sale") or 0),
                    int(r.get("own_sales_12m") or 0),
                    round(float(r.get("adjusted_monthly_sales") or 0.0), 2),
                    int(r.get("rule_id") or 0),
                    r.get("action_label") or "",
                    r.get("target_store_name") or "",
                    float(r.get("suggested_discount_pct") or 0.0),
                    bool(r.get("frees_slot")),
                    r.get("explanation") or "",
                ]
            )
            st_table.append(row_vals)

        st_next = _write_styled_table(ws_st, st_headers, st_table, start_row=1)

        st_pairs = [p for p in enter_exit_all if int(p.get("store_id") or -1) == sid]
        if st_pairs:
            p_headers = [
                "Categoría amplia",
                "Sale (Clave)",
                "Sale (Producto)",
                "Acción salida",
                "Entra (Clave)",
                "Entra (Producto)",
                "Recién llegado",
            ]
            if not hide_financials:
                p_headers.append("Valor CEDIS (MXN)")
            p_headers.append("Motivo")
            p_table: List[List[Any]] = []
            for pr in st_pairs:
                pv: List[Any] = [
                    pr.get("broad_category") or "",
                    pr.get("exit_sku") or "",
                    pr.get("exit_name") or "",
                    pr.get("exit_action") or "",
                    pr.get("enter_sku") or "",
                    pr.get("enter_name") or "",
                    bool(pr.get("enter_is_new")),
                ]
                if not hide_financials:
                    pv.append(round(float(pr.get("enter_cedis_cost_value") or 0.0), 2))
                pv.append(pr.get("reason") or "")
                p_table.append(pv)
            _write_styled_table(
                ws_st,
                p_headers,
                p_table,
                start_row=st_next + 1,
                section_title="Emparejamientos ENTRA / SALE",
            )

    # 3. Hoja: Almacén sin exhibir
    ws_unex = wb.create_sheet(title=_safe_sheet_title("Almacén sin exhibir", used_titles))
    unex_headers = [
        "Grupo",
        "Clave",
        "Producto",
        "Modelo",
        "Categoría",
        "Categoría CREATA",
        "Proveedor",
        "Piezas CEDIS",
    ]
    if not hide_financials:
        unex_headers.append("Valor CEDIS (MXN)")
    unex_headers.extend(
        [
            "Recién llegado",
            "Días disponible",
            "Ventas 12m",
            "Venta mensual ajustada",
            "Cobertura (meses)",
            "Tienda ideal",
            "Motivo tienda ideal",
            "Descuento sugerido (%)",
        ]
    )
    unex_table: List[List[Any]] = []
    for r in unex_rows:
        rv: List[Any] = [
            r.get("group_label") or "",
            r.get("sku") or "",
            r.get("name") or "",
            r.get("model_name") or "",
            r.get("category") or "",
            r.get("creata_category") or "",
            r.get("supplier_name") or "",
            int(r.get("cedis_qty") or 0),
        ]
        if not hide_financials:
            rv.append(round(float(r.get("cedis_cost_value") or 0.0), 2))
        rv.extend(
            [
                bool(r.get("is_new")),
                int(r.get("days_available") or 0),
                round(float(r.get("clean_units_12m") or 0.0), 1),
                round(float(r.get("adjusted_monthly_sales") or 0.0), 2),
                round(float(r["coverage_months"]), 1) if r.get("coverage_months") is not None else "",
                r.get("ideal_store_name") or "",
                r.get("ideal_store_reason") or "",
                float(r.get("suggested_discount_pct") or 0.0),
            ]
        )
        unex_table.append(rv)
    _write_styled_table(ws_unex, unex_headers, unex_table, start_row=1)

    # 4. Hoja: Órdenes sin coherencia
    ws_inc = wb.create_sheet(title=_safe_sheet_title("Órdenes sin coherencia", used_titles))
    inc_headers = [
        "Clave",
        "Producto",
        "Categoría",
        "Categoría CREATA",
        "Proveedor",
        "OCs abiertas",
        "Piezas por llegar",
    ]
    if not hide_financials:
        inc_headers.append("Costo OC abierta (MXN)")
    inc_headers.extend(
        [
            "Ventas 12m",
            "Venta mensual ajustada",
            "Cobertura (meses)",
            "Años cubiertos",
            "Motivo",
        ]
    )
    inc_table: List[List[Any]] = []
    for r in incoherent_rows:
        rv = [
            r.get("sku") or "",
            r.get("name") or "",
            r.get("category") or "",
            r.get("creata_category") or "",
            r.get("supplier_name") or "",
            ", ".join(str(x) for x in (r.get("po_numbers") or [])),
            int(r.get("open_po_qty") or 0),
        ]
        if not hide_financials:
            rv.append(round(float(r.get("open_po_cost") or 0.0), 2))
        rv.extend(
            [
                round(float(r.get("clean_units_12m") or 0.0), 1),
                round(float(r.get("adjusted_monthly_sales") or 0.0), 2),
                round(float(r["coverage_months"]), 1) if r.get("coverage_months") is not None else "",
                round(float(r["years_covered"]), 2) if r.get("years_covered") is not None else "",
                r.get("reason") or "",
            ]
        )
        inc_table.append(rv)
    _write_styled_table(ws_inc, inc_headers, inc_table, start_row=1)

    # 5. Hoja: Ganadores por tienda
    ws_win = wb.create_sheet(title=_safe_sheet_title("Ganadores por tienda", used_titles))
    win_headers = [
        "Tienda",
        "Posición",
        "Clave",
        "Producto",
        "Categoría",
        "Ventas tienda 12m",
        "Piezas en tienda",
        "Piezas CEDIS",
        "Venta mensual ajustada",
        "Cobertura (meses)",
    ]
    win_table: List[List[Any]] = []
    winners_map = winners_by_store or {}
    for st in scoped_stores:
        sid = int(st["id"])
        st_name = st.get("name") or st.get("code") or f"Tienda {sid}"
        wlist = winners_map.get(sid) or winners_map.get(str(sid)) or []
        for rank, w in enumerate(wlist, start=1):
            win_table.append(
                [
                    w.get("store_name") or st_name,
                    int(w.get("rank") or rank),
                    w.get("sku") or "",
                    w.get("name") or "",
                    w.get("category") or "",
                    round(float(w.get("store_sales_12m", w.get("sales_12m", 0.0)) or 0.0), 1),
                    int(w.get("store_qty", w.get("pieces", 0)) or 0),
                    int(w.get("cedis_qty") or 0),
                    round(float(w.get("adjusted_monthly_sales") or 0.0), 2),
                    round(float(w["coverage_months"]), 1) if w.get("coverage_months") is not None else "",
                ]
            )
    _write_styled_table(ws_win, win_headers, win_table, start_row=1)

    # 6. Hoja: Fuera del análisis
    ws_out = wb.create_sheet(title=_safe_sheet_title("Fuera del análisis", used_titles))
    out_headers = ["Clave", "Producto", "Categoría", "Categoría CREATA", "Proveedor", "Piezas"]
    if not hide_financials:
        out_headers.append("Valor costo (MXN)")
    out_headers.append("Motivo")
    out_table: List[List[Any]] = []
    for r in out_of_analysis_rows:
        rv = [
            r.get("sku") or "",
            r.get("name") or "",
            r.get("category") or "",
            r.get("creata_category") or "",
            r.get("supplier_name") or "",
            int(r.get("pieces") or 0),
        ]
        if not hide_financials:
            rv.append(round(float(r.get("cost_value") or 0.0), 2))
        rv.append(r.get("reason") or "")
        out_table.append(rv)
    _write_styled_table(ws_out, out_headers, out_table, start_row=1)

    # 7. Hoja: Kit de camas
    ws_kit = wb.create_sheet(title=_safe_sheet_title("Kit de camas", used_titles))
    kit_headers = [
        "Tienda",
        "Componente",
        "Medida",
        "Camas exhibidas",
        "Por cama",
        "Requerido",
        "Cubierto exacto",
        "Cubierto sin medida",
        "Cubierto total",
        "Faltante",
        "Excedente tienda",
        "Disponible CEDIS",
        "Plan de reposición",
    ]
    kit_table: List[List[Any]] = []
    for r in kit_board_rows:
        plan_txt = "; ".join(
            f"{step.get('action')}: {step.get('qty')} ({step.get('from_location')})"
            for step in (r.get("replenishment_plan") or [])
        )
        kit_table.append(
            [
                r.get("store_name") or "",
                r.get("kit_component_label") or r.get("kit_component") or "",
                r.get("kit_size_label") or r.get("kit_size") or "",
                int(r.get("beds_exhibited") or 0),
                int(r.get("per_bed_qty") or 0),
                int(r.get("required_qty") or 0),
                int(r.get("assigned_exact_qty") or 0),
                int(r.get("assigned_sizeless_qty") or 0),
                int(r.get("covered_qty") or 0),
                int(r.get("shortage_qty") or 0),
                int(r.get("surplus_in_store_qty") or 0),
                int(r.get("cedis_available_qty") or 0),
                plan_txt,
            ]
        )
    kit_next = _write_styled_table(ws_kit, kit_headers, kit_table, start_row=1)
    if kit_transfer_rows:
        _write_styled_table(
            ws_kit,
            ["Prioridad", "Acción", "Clave", "Producto", "Componente", "Medida", "Origen", "Destino", "Cantidad", "Motivo"],
            [
                [
                    int(t.get("priority") or 0),
                    t.get("action") or "",
                    t.get("sku") or "",
                    t.get("name") or "",
                    t.get("kit_component_label") or t.get("kit_component") or "",
                    t.get("kit_size") or "",
                    t.get("from_location") or "",
                    t.get("to_store_name") or "",
                    int(t.get("qty") or 0),
                    t.get("reason") or "",
                ]
                for t in kit_transfer_rows
            ],
            start_row=kit_next + 1,
            section_title="Sugerencias de reposición y traslado (CEDIS -> excedente tienda -> compra)",
        )

    # 8. Hoja: Display protegido
    ws_dp = wb.create_sheet(title=_safe_sheet_title("Display protegido", used_titles))
    dp_headers = [
        "Tienda",
        "Tipo protección",
        "Clave",
        "Producto",
        "Categoría",
        "Componente",
        "Medida",
        "Total tienda",
        "Protegidas",
        "Libres tienda",
        "CEDIS",
        "Motivo",
    ]
    dp_table = [
        [
            r.get("store_name") or "",
            r.get("protected_type") or "",
            r.get("sku") or "",
            r.get("name") or "",
            r.get("category") or "",
            r.get("kit_component_label") or r.get("kit_component") or "",
            r.get("kit_size_label") or r.get("kit_size") or "",
            int(r.get("total_store_qty") or 0),
            int(r.get("protected_qty") or 0),
            int(r.get("unprotected_store_qty") or 0),
            int(r.get("cedis_qty") or 0),
            r.get("reason") or "",
        ]
        for r in display_prot_rows
    ]
    _write_styled_table(ws_dp, dp_headers, dp_table, start_row=1)

    output = io.BytesIO()
    wb.save(output)
    wb.close()
    output.seek(0)
    return output


def export_doc5_discounts_to_excel(
    doc5_bundle: Dict[str, Any],
    *,
    hide_financials: bool = False,
) -> io.BytesIO:
    """Genera el libro Excel 'Descuentos sugeridos' DOC 5 Sec. 9 en memoria (sin disco).

    Hojas exactas:
    - `Resumen`
    - `Descuentos por producto`
    - `Nuevos en evaluación`
    - `No descontar`
    - `TOP con exceso`
    """
    wb = openpyxl.Workbook()
    used_titles: set[str] = set()

    disc = doc5_bundle.get("doc5_discounts") or {}
    d_sum = disc.get("summary") or {}
    disc_rows = list(disc.get("discounts_by_product") or [])
    new_rows = list(disc.get("new_in_evaluation") or [])
    nodisc_rows = list(disc.get("no_discount") or [])
    top_rows = list(disc.get("top_with_excess") or [])
    as_of_str = str(doc5_bundle.get("as_of") or "")

    # 1. Hoja: Resumen
    ws_res = wb.active
    ws_res.title = _safe_sheet_title("Resumen", used_titles)
    sum_rows: List[List[Any]] = [
        ["Fecha de corte", as_of_str],
        ["Total productos evaluados", int(d_sum.get("total_evaluated", 0))],
        ["Con descuento sugerido", int(d_sum.get("with_discount_count", len(disc_rows)))],
        ["Sugerir envío a outlet", int(d_sum.get("suggest_outlet_count", 0))],
        ["Nuevos en evaluación (<60d)", int(d_sum.get("new_in_evaluation_count", len(new_rows)))],
        ["No descontar", int(d_sum.get("no_discount_count", len(nodisc_rows)))],
        ["TOP con exceso de cobertura", int(d_sum.get("top_with_excess_count", len(top_rows)))],
        ["Fuera del análisis", int(d_sum.get("out_of_analysis_count", 0))],
    ]
    if not hide_financials:
        sum_rows.insert(3, ["Bajo costo (sin piso de margen)", int(d_sum.get("below_cost_count", 0))])
    next_r = _write_styled_table(ws_res, ["Indicador", "Valor"], sum_rows, start_row=1)

    tier_counts: Dict[int, int] = {}
    for r in disc_rows:
        pct = int(round(float(r.get("suggested_discount_pct") or 0.0)))
        tier_counts[pct] = tier_counts.get(pct, 0) + 1
    if tier_counts:
        _write_styled_table(
            ws_res,
            ["Descuento sugerido (%)", "Productos"],
            [[pct, cnt] for pct, cnt in sorted(tier_counts.items())],
            start_row=next_r + 1,
            section_title="Distribución por escalón de descuento",
        )

    # 2. Hoja: Descuentos por producto
    ws_dp = wb.create_sheet(title=_safe_sheet_title("Descuentos por producto", used_titles))
    dp_headers = [
        "Clave",
        "Producto",
        "Categoría",
        "Familia",
        "Categoría CREATA",
        "Proveedor",
        "Piezas",
        "Evaluables",
        "Protegidas",
        "Precio lista (MXN)",
    ]
    if not hide_financials:
        dp_headers.extend(["Costo unitario (MXN)", "Valor costo (MXN)"])
    dp_headers.extend(
        [
            "Descuento actual (%)",
            "Descuento sugerido (%)",
            "Precio con descuento (MXN)",
        ]
    )
    if not hide_financials:
        dp_headers.extend(["Margen post-descuento (%)", "Bajo costo"])
    dp_headers.extend(
        [
            "Revisar precio",
            "Tope EXMAE",
            "Sugerir outlet",
            "Ventas 12m",
            "Meses disponibles",
            "Venta mensual ajustada",
            "Días sin venta red",
            "Cobertura (meses)",
            "Paso regla",
            "Motivo",
        ]
    )
    dp_table: List[List[Any]] = []
    for r in disc_rows:
        rv: List[Any] = [
            r.get("sku") or "",
            r.get("name") or "",
            r.get("category") or "",
            r.get("family") or "",
            r.get("creata_category") or "",
            r.get("supplier_name") or "",
            int(r.get("pieces") or 0),
            int(r.get("evaluatable_pieces") or 0),
            int(r.get("protected_display_qty") or 0),
            round(float(r.get("list_price") or 0.0), 2),
        ]
        if not hide_financials:
            rv.extend(
                [
                    round(float(r.get("unit_cost") or 0.0), 2),
                    round(float(r.get("cost_value") or 0.0), 2),
                ]
            )
        disc_price_cell = "Revisar precio" if r.get("price_review_flag") else (
            round(float(r["discounted_price"]), 2) if r.get("discounted_price") is not None else ""
        )
        rv.extend(
            [
                float(r.get("current_discount_pct") or 0.0),
                float(r.get("suggested_discount_pct") or 0.0),
                disc_price_cell,
            ]
        )
        if not hide_financials:
            rv.extend(
                [
                    round(float(r["margin_after_pct"]), 1) if r.get("margin_after_pct") is not None else "",
                    bool(r.get("below_cost")),
                ]
            )
        rv.extend(
            [
                bool(r.get("price_review_flag")),
                bool(r.get("exmae_capped")),
                bool(r.get("suggest_outlet")),
                round(float(r.get("clean_units_12m") or 0.0), 1),
                round(float(r.get("months_available") or 0.0), 2),
                round(float(r.get("adjusted_monthly_sales") or 0.0), 2),
                int(r.get("days_no_sale_network") or 0),
                round(float(r["coverage_months"]), 1) if r.get("coverage_months") is not None else "",
                int(r.get("rule_step") or 0),
                r.get("reason") or "",
            ]
        )
        dp_table.append(rv)
    _write_styled_table(ws_dp, dp_headers, dp_table, start_row=1)

    # 3. Hoja: Nuevos en evaluación
    ws_new = wb.create_sheet(title=_safe_sheet_title("Nuevos en evaluación", used_titles))
    new_headers = ["Clave", "Producto", "Categoría", "Familia", "Categoría CREATA", "Proveedor", "Piezas", "Precio lista (MXN)"]
    if not hide_financials:
        new_headers.append("Valor costo (MXN)")
    new_headers.extend(["Días disponible", "Meses disponibles", "Ventas 12m", "Venta mensual ajustada", "Cobertura (meses)", "Motivo"])
    new_table: List[List[Any]] = []
    for r in new_rows:
        rv = [
            r.get("sku") or "",
            r.get("name") or "",
            r.get("category") or "",
            r.get("family") or "",
            r.get("creata_category") or "",
            r.get("supplier_name") or "",
            int(r.get("pieces") or 0),
            round(float(r.get("list_price") or 0.0), 2),
        ]
        if not hide_financials:
            rv.append(round(float(r.get("cost_value") or 0.0), 2))
        rv.extend(
            [
                int(r.get("days_available") or 0),
                round(float(r.get("months_available") or 0.0), 2),
                round(float(r.get("clean_units_12m") or 0.0), 1),
                round(float(r.get("adjusted_monthly_sales") or 0.0), 2),
                round(float(r["coverage_months"]), 1) if r.get("coverage_months") is not None else "",
                r.get("reason") or "",
            ]
        )
        new_table.append(rv)
    _write_styled_table(ws_new, new_headers, new_table, start_row=1)

    # 4. Hoja: No descontar
    ws_nd = wb.create_sheet(title=_safe_sheet_title("No descontar", used_titles))
    nd_headers = ["Clave", "Producto", "Categoría", "Familia", "Categoría CREATA", "Proveedor", "Piezas", "Precio lista (MXN)"]
    if not hide_financials:
        nd_headers.append("Valor costo (MXN)")
    nd_headers.extend(["Ventas 12m", "Venta mensual ajustada", "Cobertura (meses)", "Paso regla", "Motivo"])
    nd_table: List[List[Any]] = []
    for r in nodisc_rows:
        rv = [
            r.get("sku") or "",
            r.get("name") or "",
            r.get("category") or "",
            r.get("family") or "",
            r.get("creata_category") or "",
            r.get("supplier_name") or "",
            int(r.get("pieces") or 0),
            round(float(r.get("list_price") or 0.0), 2),
        ]
        if not hide_financials:
            rv.append(round(float(r.get("cost_value") or 0.0), 2))
        rv.extend(
            [
                round(float(r.get("clean_units_12m") or 0.0), 1),
                round(float(r.get("adjusted_monthly_sales") or 0.0), 2),
                round(float(r["coverage_months"]), 1) if r.get("coverage_months") is not None else "",
                int(r.get("rule_step") or 0),
                r.get("reason") or "",
            ]
        )
        nd_table.append(rv)
    _write_styled_table(ws_nd, nd_headers, nd_table, start_row=1)

    # 5. Hoja: TOP con exceso
    ws_top = wb.create_sheet(title=_safe_sheet_title("TOP con exceso", used_titles))
    top_headers = ["Clave", "Producto", "Categoría", "Proveedor", "Piezas", "Precio lista (MXN)"]
    if not hide_financials:
        top_headers.append("Valor costo (MXN)")
    top_headers.extend(["Ventas 12m", "Venta mensual ajustada", "Cobertura (meses)", "Motivo"])
    top_table: List[List[Any]] = []
    for r in top_rows:
        rv = [
            r.get("sku") or "",
            r.get("name") or "",
            r.get("category") or "",
            r.get("supplier_name") or "",
            int(r.get("pieces") or 0),
            round(float(r.get("list_price") or 0.0), 2),
        ]
        if not hide_financials:
            rv.append(round(float(r.get("cost_value") or 0.0), 2))
        rv.extend(
            [
                round(float(r.get("clean_units_12m") or 0.0), 1),
                round(float(r.get("adjusted_monthly_sales") or 0.0), 2),
                round(float(r["coverage_months"]), 1) if r.get("coverage_months") is not None else "",
                r.get("reason") or "",
            ]
        )
        top_table.append(rv)
    _write_styled_table(ws_top, top_headers, top_table, start_row=1)

    output = io.BytesIO()
    wb.save(output)
    wb.close()
    output.seek(0)
    return output

