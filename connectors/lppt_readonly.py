"""Conector 100% SOLO LECTURA para LPPT PROVEDORES (Google Sheets) y `LPPT/sheet_data.csv`.

Reglas de seguridad:
- Scope estricto: `https://www.googleapis.com/auth/spreadsheets.readonly`.
- PROHIBIDO modificar, escribir o crear archivos en Google Sheets o en `G:\\Mi unidad\\PROYECTOS FINALES\\LPPT`.
- Lee credenciales en tiempo de ejecución desde variables de entorno o `PROMOCION/.env` (sin loguear secretos).
"""

from __future__ import annotations

import csv
import json
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from dotenv import dotenv_values
from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account

SHEETS_READONLY_SCOPE = ["https://www.googleapis.com/auth/spreadsheets.readonly"]
DEFAULT_SPREADSHEET_ID = "1t78KDg_DMbGfauNWRrjUc3ULh-SzrxO9XwOHPrtJtWE"
DEFAULT_PRINCIPAL_SHEET = "Principal"
DEFAULT_PRICELIST_SHEET = "Lista de precio"

_PARENTS = Path(__file__).resolve().parents
ROOT_PROMOCION_ENV: Optional[Path] = (_PARENTS[2] / ".env") if len(_PARENTS) > 2 else None
DEFAULT_LPPT_CSV_PATH = Path(
    os.environ.get("PANEL_MAESTRO_LPPT_CSV_PATH", r"G:\Mi unidad\PROYECTOS FINALES\LPPT\sheet_data.csv")
)


def _safe_is_file(path: Optional[Path]) -> bool:
    if path is None:
        return False
    try:
        return path.is_file()
    except OSError:
        return False


def _parse_service_account_json(raw: str) -> Dict[str, Any]:
    cleaned = raw.strip()
    try:
        info = json.loads(cleaned)
    except json.JSONDecodeError:
        info = json.loads(cleaned, strict=False)
    if isinstance(info, dict) and isinstance(info.get("private_key"), str):
        info["private_key"] = info["private_key"].replace("\\n", "\n")
    return info


def _to_float(raw: Any) -> float:
    if raw is None:
        return 0.0
    s = str(raw).strip()
    if not s or s.startswith("#") or s.upper() in ("N/A", "NA", "-"):
        return 0.0
    s = re.sub(r"[^0-9.\-]", "", s.replace(",", ""))
    if not s or s in ("-", "."):
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def _parse_date_to_iso(raw: Any) -> Optional[str]:
    """Convierte fechas de LPPT (d/m/YYYY, m/d/YYYY, YYYY-MM-DD) a YYYY-MM-DD."""
    s = str(raw or "").strip()
    if not s or s.startswith("#"):
        return None
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y", "%m/%d/%Y", "%d/%m/%y"):
        try:
            dt = datetime.strptime(s, fmt)
            if 2020 <= dt.year <= 2035:
                return dt.strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


class LPPTReadOnlyClient:
    """Extrae órdenes de compra abiertas (`Principal`), lista de precios (`Lista de precio`)
    y metadatos de catálogo (`LPPT/sheet_data.csv`) estrictamente en SOLO LECTURA."""

    def __init__(self, csv_path: Optional[Path] = None) -> None:
        self._lock = threading.RLock()
        self._service = None
        self.csv_path = csv_path or DEFAULT_LPPT_CSV_PATH

    def _resolve_config(self) -> Dict[str, str]:
        cfg = {
            "sa_json": os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip(),
            "sa_path": os.getenv("GOOGLE_SERVICE_ACCOUNT_PATH", "").strip(),
            "spreadsheet_id": os.getenv("LPPT_SPREADSHEET_ID", "").strip(),
            "sheet_name": os.getenv("LPPT_SHEET_NAME", "").strip(),
        }
        if _safe_is_file(ROOT_PROMOCION_ENV):
            env_vals = dotenv_values(str(ROOT_PROMOCION_ENV))
            cfg["sa_json"] = cfg["sa_json"] or (env_vals.get("GOOGLE_SERVICE_ACCOUNT_JSON") or "").strip()
            cfg["sa_path"] = cfg["sa_path"] or (env_vals.get("GOOGLE_SERVICE_ACCOUNT_PATH") or "").strip()
            cfg["spreadsheet_id"] = cfg["spreadsheet_id"] or (env_vals.get("LPPT_SPREADSHEET_ID") or "").strip()
            cfg["sheet_name"] = cfg["sheet_name"] or (env_vals.get("LPPT_SHEET_NAME") or "").strip()

        cfg["spreadsheet_id"] = cfg["spreadsheet_id"] or DEFAULT_SPREADSHEET_ID
        cfg["sheet_name"] = cfg["sheet_name"] or DEFAULT_PRINCIPAL_SHEET
        return cfg

    def has_credentials(self) -> bool:
        cfg = self._resolve_config()
        return bool(cfg["sa_json"] or (cfg["sa_path"] and os.path.isfile(cfg["sa_path"])))

    def _get_session(self) -> AuthorizedSession:
        with self._lock:
            if self._service is not None:
                return self._service
            cfg = self._resolve_config()
            if cfg["sa_json"]:
                creds = service_account.Credentials.from_service_account_info(
                    _parse_service_account_json(cfg["sa_json"]),
                    scopes=SHEETS_READONLY_SCOPE,
                )
            elif cfg["sa_path"] and os.path.isfile(cfg["sa_path"]):
                creds = service_account.Credentials.from_service_account_file(
                    cfg["sa_path"],
                    scopes=SHEETS_READONLY_SCOPE,
                )
            else:
                raise RuntimeError("Faltan credenciales de Google Sheets (solo lectura) para LPPT.")

            self._service = AuthorizedSession(creds)
            return self._service

    def _sheets_get_values(self, spreadsheet_id: str, cell_range: str, timeout: float = 30.0) -> Dict[str, Any]:
        """Consulta Google Sheets API v4 en SOLO LECTURA vía `requests` (compatible con proxies HTTP/HTTPS)."""
        session = self._get_session()
        encoded_range = quote(cell_range, safe="")
        url = f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}/values/{encoded_range}"
        with self._lock:
            resp = session.get(url, timeout=timeout)
        resp.raise_for_status()
        return resp.json() if resp.content else {}

    def fetch_open_purchase_orders(self) -> Dict[str, Any]:
        """Lee la hoja `Principal` de LPPT PROVEDORES (solo lectura) con todas las columnas de OC."""
        t0 = time.monotonic()
        cfg = self._resolve_config()
        resp = self._sheets_get_values(cfg["spreadsheet_id"], f"'{cfg['sheet_name']}'!A1:Z", timeout=30.0)
        rows = resp.get("values", [])
        if len(rows) < 3:
            return {"orders": [], "rows_count": 0, "distinct_skus": 0, "elapsed_sec": round(time.monotonic() - t0, 2)}

        headers = [str(c).strip() for c in rows[0]]
        row2_ids = [str(c).strip() for c in rows[1]]

        def _col(code: str, header_kw: str, default_idx: int) -> int:
            for i, cid in enumerate(row2_ids):
                if cid == code:
                    return i
            for i, h in enumerate(headers):
                if header_kw.lower() in h.lower():
                    return i
            return default_idx

        idx_urg = _col("URG00A", "urgente", 0)
        idx_prov = _col("PRO00R", "proveedor", 1)
        idx_fcomp = _col("FEC00A", "fecha compra", 2)
        idx_odc = _col("ORD00A", "orden de compra", 3)
        idx_fprom = _col("FEC00S", "fecha compromiso", 5)
        idx_cant = _col("CAN00D", "cantidad", 6)
        idx_env = _col("CAN00A", "cantidad enviada", 7)
        idx_prod = _col("PRO00O", "producto", 8)
        idx_clave = _col("CLA00E", "clave", 9)
        idx_monto = _col("MON00O", "monto", 11)
        idx_folio = _col("FOL00A", "folio venta", 12)
        idx_fent = _col("FEC00A2", "fecha de entrega", 14)
        idx_cli = _col("CLI00E", "cliente", 15)
        idx_est = _col("EST00S", "estatus", 16)
        idx_cprov = _col("COM00R", "comentario proveedor", 17)
        idx_ccomp = _col("COM00S", "comentarios compras", 18)
        idx_cbm = _col("MET00S", "metros cubicos", 20)

        def _cell(r: List[str], i: int) -> str:
            return str(r[i]).strip() if i < len(r) else ""

        orders: List[Dict[str, Any]] = []
        skus_seen: set[str] = set()

        for row_num, r in enumerate(rows[2:], start=3):
            sku = _cell(r, idx_clave).upper()
            if not sku:
                continue
            qty_ordered = max(0.0, _to_float(_cell(r, idx_cant)))
            qty_shipped = max(0.0, _to_float(_cell(r, idx_env)))
            if qty_ordered <= 0:
                continue
            qty_pending = max(0.0, qty_ordered - qty_shipped)

            estatus = _cell(r, idx_est) or "Pedido"
            if estatus.lower() in ("cancelado", "cancelada", "recibido", "recibida", "entregado", "entregada"):
                continue

            sale_folio = _cell(r, idx_folio)
            client = _cell(r, idx_cli)
            is_customer = bool(sale_folio or client)

            order_date = _parse_date_to_iso(_cell(r, idx_fcomp))
            promised_date = _parse_date_to_iso(_cell(r, idx_fprom)) or _parse_date_to_iso(_cell(r, idx_fent))
            odc_raw = _cell(r, idx_odc)
            po_number = f"LPPT-{odc_raw}" if odc_raw else f"LPPT-ROW-{row_num}"

            skus_seen.add(sku)
            orders.append(
                {
                    "row_num": row_num,
                    "po_number": po_number,
                    "raw_odc": odc_raw,
                    "supplier_name": _cell(r, idx_prov) or "Sin proveedor",
                    "order_date": order_date,
                    "promised_date": promised_date,
                    "qty_ordered": qty_ordered,
                    "qty_shipped": qty_shipped,
                    "qty_pending": qty_pending,
                    "product_name": _cell(r, idx_prod) or sku,
                    "sku": sku,
                    "amount": _to_float(_cell(r, idx_monto)),
                    "sale_folio": sale_folio,
                    "client": client,
                    "is_for_customer_order": is_customer,
                    "status": estatus,
                    "urgent_flag": _cell(r, idx_urg),
                    "supplier_comment": _cell(r, idx_cprov),
                    "purchasing_comment": _cell(r, idx_ccomp),
                    "cbm_total": _to_float(_cell(r, idx_cbm)),
                }
            )

        return {
            "source": "lppt_principal",
            "mode": "solo_lectura",
            "scope": SHEETS_READONLY_SCOPE[0],
            "elapsed_sec": round(time.monotonic() - t0, 2),
            "rows_count": len(orders),
            "distinct_skus": len(skus_seen),
            "customer_order_lines": sum(1 for o in orders if o["is_for_customer_order"]),
            "inventory_order_lines": sum(1 for o in orders if not o["is_for_customer_order"]),
            "orders": orders,
        }

    def fetch_price_list(self) -> Dict[str, Dict[str, Any]]:
        """Lee la pestaña `Lista de precio` de LPPT PROVEDORES (solo lectura)."""
        cfg = self._resolve_config()
        resp = self._sheets_get_values(cfg["spreadsheet_id"], f"'{DEFAULT_PRICELIST_SHEET}'!A1:G", timeout=30.0)
        rows = resp.get("values", [])
        if len(rows) < 2:
            return {}

        catalog: Dict[str, Dict[str, Any]] = {}
        for r in rows[1:]:
            if not r:
                continue
            sku = str(r[0]).strip().upper()
            if not sku or sku.startswith("#"):
                continue
            catalog[sku] = {
                "sku": sku,
                "name": str(r[1]).strip() if len(r) > 1 else "",
                "supplier_name": str(r[2]).strip() if len(r) > 2 else "",
                "catalog_subcategory": str(r[3]).strip() if len(r) > 3 else "",
                "model_name": str(r[4]).strip() if len(r) > 4 else "",
                "list_price": _to_float(r[5] if len(r) > 5 else None),
                "cost": _to_float(r[6] if len(r) > 6 else None),
            }
        return catalog

    def fetch_local_sheet_data_csv(self) -> Dict[str, Dict[str, Any]]:
        """Lee en SOLO LECTURA `LPPT/sheet_data.csv` sin copiar ni modificar el archivo.

        En entornos nube (Render Linux sin unidad G:) omite el CSV limpiamente sin error.
        """
        if not _safe_is_file(self.csv_path):
            return {}

        metadata: Dict[str, Dict[str, Any]] = {}
        with self.csv_path.open("r", encoding="utf-8-sig", errors="replace") as f:
            reader = csv.reader(f)
            _group_row = next(reader, [])
            headers = [h.strip().upper() for h in next(reader, [])]
            if not headers:
                return {}

            def _idx(name: str, occurrence: int = 0) -> Optional[int]:
                matches = [i for i, h in enumerate(headers) if h == name]
                return matches[occurrence] if len(matches) > occurrence else None

            i_sku = _idx("SKU") or 0
            i_old_name = _idx("NOMBRE VIEJO")
            i_new_name = _idx("NOMBRE NUEVO")
            i_m3 = _idx("METRO 3")
            i_cbm = _idx("METRO CUBICO")
            i_prov = _idx("PROVEDOR")
            i_cat = _idx("CATEGORIA")
            i_rama = _idx("RAMA")
            i_price = _idx("PRECIO")
            i_cost = _idx("COSTO")
            i_sup_price = _idx("PRECIO DEL PROVEEDOR")
            i_lt = _idx("TIEMPO DE ENTREGA")
            i_color = _idx("COLOR DE TELA")
            i_model = _idx("MODELO")
            i_dims = _idx("MEDIDAS")

            def _val(row: List[str], idx: Optional[int]) -> str:
                if idx is None or idx >= len(row):
                    return ""
                v = row[idx].strip()
                return "" if v.startswith("#") else v

            for row in reader:
                if not row:
                    continue
                sku = _val(row, i_sku).upper()
                if not sku:
                    continue
                cbm_val = _to_float(_val(row, i_cbm)) or _to_float(_val(row, i_m3))
                lt_raw = _to_float(_val(row, i_lt))
                prod_days = int(round(lt_raw)) if 1 <= lt_raw <= 365 else None
                cost_val = _to_float(_val(row, i_cost)) or _to_float(_val(row, i_sup_price))
                price_val = _to_float(_val(row, i_price))

                metadata[sku] = {
                    "sku": sku,
                    "name": _val(row, i_new_name) or _val(row, i_old_name),
                    "supplier_name": _val(row, i_prov),
                    "catalog_subcategory": _val(row, i_cat),
                    "raw_rama": _val(row, i_rama),
                    "list_price": price_val if price_val > 0 else None,
                    "cost": cost_val if cost_val > 0 else None,
                    "cbm": round(cbm_val, 4) if 0.001 <= cbm_val <= 30.0 else None,
                    "production_days": prod_days,
                    "fabric_color": _val(row, i_color),
                    "model_name": _val(row, i_model),
                    "dimensions": _val(row, i_dims),
                }
        return metadata

    def fetch_all(self) -> Dict[str, Any]:
        """Extrae todas las fuentes LPPT (Google Sheets Principal + Lista de precio + CSV local)."""
        t0 = time.monotonic()
        po_res = self.fetch_open_purchase_orders()
        pricelist = self.fetch_price_list()
        csv_meta = self.fetch_local_sheet_data_csv()
        return {
            "source": "lppt",
            "mode": "solo_lectura",
            "elapsed_sec": round(time.monotonic() - t0, 2),
            "purchase_orders": po_res,
            "price_list_count": len(pricelist),
            "price_list": pricelist,
            "csv_metadata_count": len(csv_meta),
            "csv_metadata": csv_meta,
            "csv_available": _safe_is_file(self.csv_path),
        }


_DEFAULT_LPPT_CLIENT = LPPTReadOnlyClient()


def get_lppt_client() -> LPPTReadOnlyClient:
    return _DEFAULT_LPPT_CLIENT
