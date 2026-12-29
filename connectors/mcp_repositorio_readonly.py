"""Conector 100% SOLO LECTURA en memoria (RAM) hacia `ikerreyna3942-debug/MCP-REPOCITORIO` (rama `main`).

Reglas estrictas (`GEMINI.md` y Prompt Maestro Sec. 6, 16 y 20):
- 100% SOLO LECTURA vía HTTPS GET (`raw.githubusercontent.com` / `api.github.com`).
- CERO COPIAS: nunca clona, descarga ni guarda archivos `.js`/`.json`/fotos en disco.
- Parsing 100% seguro (`json.JSONDecoder().raw_decode` + `gzip`/`base64`, cero `eval`/`exec`).
- Extrae ÚNICAMENTE los campos solicitados por el Panel Maestro (PM Sec. 6 y 16) que
  realmente existen en origen:
  * `dimensions` (medidas ancho × fondo × alto o medida de catálogo)
  * `cbm` (volumen real en m³ de `admin-data` / `admin-sku-db`)
  * `model_name` (solo cuando falta y no es etiqueta `DESC-*`)
  * `characteristics` (Tela, Color, Madera, Acabado reales — sin textos genéricos)
  * `set_number`, `set_role`, `set_qty_per_set`, `is_modular`, `modular_typical_config`
    (salas modulares reales de `admin-salas.js`)
  * `cost_with_iva` / `list_price_with_iva` (solo como respaldo si faltan en SMueblería/LPPT,
    validando estrictamente que `price > cost * 1.05` para no confundir costo con precio de lista)
  * Referencias directas de fotos de producto y 2ª foto de tela/acabado (`raw.githubusercontent.com`
    y `file_id` verificados de Google Drive en RAM).
- EXCLUYE explícitamente todo lo fuera de alcance del proyecto (cotizador B2B, seguimiento,
  historial, creadores de catálogo, Apps Script, HTML/CSS/SW, inventarios estáticos `col[15]`
  y tiempos de entrega con buffer `col[14]`/`col[20]`).
"""

from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
import zlib
from typing import Any, Dict, List, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter

ALLOWED_MCP_READONLY: bool = True
MCP_MAX_GZIP_DECOMPRESSED_BYTES: int = 32 * 1024 * 1024
MCP_DEFAULT_TIMEOUT_SEC: float = 10.0

MCP_REPO_OWNER: str = os.environ.get("MCP_REPO_OWNER", os.environ.get("PANEL_MAESTRO_PHOTOS_OWNER", "ikerreyna3942-debug"))
MCP_REPO_NAME: str = os.environ.get("MCP_REPO_NAME", os.environ.get("PANEL_MAESTRO_PHOTOS_REPO", "MCP-REPOCITORIO"))
MCP_REPO_BRANCH: str = os.environ.get("MCP_REPO_BRANCH", os.environ.get("PANEL_MAESTRO_PHOTOS_BRANCH", "main"))
MCP_CACHE_TTL_SECONDS: int = int(os.environ.get("PANEL_MAESTRO_MCP_TTL_SEC", "900"))


def _safe_gzip_decompress(compressed_bytes: bytes, max_bytes: int = MCP_MAX_GZIP_DECOMPRESSED_BYTES) -> bytes:
    """Descomprime gzip en RAM con tope estricto de bytes para evitar bombas gzip."""
    if len(compressed_bytes) > max_bytes:
        raise ValueError("Payload comprimido excede el límite permitido en RAM.")
    decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = decomp.decompress(compressed_bytes, max_bytes + 1)
    if len(out) > max_bytes or decomp.unconsumed_tail:
        raise ValueError(f"Payload gzip descomprimido excede el límite de {max_bytes} bytes.")
    tail = decomp.flush()
    if len(out) + len(tail) > max_bytes:
        raise ValueError(f"Payload gzip descomprimido excede el límite de {max_bytes} bytes.")
    return out + tail

MCP_INCLUDED_FILES: Tuple[str, ...] = (
    "admin-data-1.js",
    "admin-data-2.js",
    "admin-sku-db-1.js",
    "admin-sku-db-2.js",
    "admin-salas.js",
    "creata-finishes.js",
    "inventario-data-1.js",
    "inventario-data-2.js",
    "inventario-data-3.js",
)

MCP_EXCLUDED_OUT_OF_SCOPE: Tuple[str, ...] = (
    "cotizador B2B (inventario.html, inventario-app.js, catalogo-cliente.html, app-creata.js)",
    "seguimiento e historial de cotizaciones (seguimiento-app.js, historial-app.js, crear-catalogo-app.js)",
    "alta de fotos / Apps Script / PWA (fotos-productos-app.js, AppsScript_*.gs, *-sw.js, *-manifest.json)",
    "existencias estáticas de snapshot (inventario-data col[15]) — manda SMueblería ERP en vivo",
    "tiempos de entrega con buffer comercial +7/+37d (inventario-data col[14]/col[20]) — manda LPPT",
    "descripciones genéricas de categoría (inventario-data col[11]) y folios/fechas de cotización (col[17..19])",
)

_DRIVE_ID_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"/file/d/([A-Za-z0-9_-]{10,128})"),
    re.compile(r"[?&]id=([A-Za-z0-9_-]{10,128})"),
)
_DRIVE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,128}$")
_MONEY_RE = re.compile(r"[^0-9.]")
_CBM_RE = re.compile(r"([0-9]+(?:[.,][0-9]+)?)")
_CM_NUM_RE = re.compile(r"([0-9]+(?:[.,][0-9]+)?)")

_GENERIC_TEXT_PLACEHOLDERS = frozenset(
    {
        "",
        "-",
        "--",
        ".",
        "N/A",
        "NA",
        "S/N",
        "SIN DEFINIR",
        "SIN DATO",
        "NINGUNO",
        "NINGUNA",
        "TEJIDO TEXTIL",
        "TEXTIL DE CAMA",
        "ACCESORIO",
    }
)


def _clean_space(raw: Any) -> str:
    return " ".join(str(raw or "").strip().split())


def _extract_json_after_assignment(js_text: str, var_pattern: str) -> Any:
    """Extrae un literal JSON después de una asignación JS usando `json.JSONDecoder` (cero `eval`)."""
    m = re.search(var_pattern, js_text)
    if not m:
        raise ValueError(f"Patrón JS no encontrado: {var_pattern}")
    tail = js_text[m.end() :].lstrip()
    decoder = json.JSONDecoder()
    obj, _ = decoder.raw_decode(tail)
    return obj


def _parse_money(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return round(val, 2) if val > 0 else None
    cleaned = _MONEY_RE.sub("", str(raw))
    if not cleaned:
        return None
    try:
        val = float(cleaned)
    except ValueError:
        return None
    return round(val, 2) if val > 0 else None


def _parse_cbm(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
    else:
        m = _CBM_RE.search(str(raw))
        if not m:
            return None
        try:
            val = float(m.group(1).replace(",", "."))
        except ValueError:
            return None
    if 0.001 <= val <= 30.0:
        return round(val, 4)
    return None


def _format_dimensions(
    width: Any = None,
    depth: Any = None,
    height: Any = None,
    raw_dim: Any = None,
) -> str:
    """Normaliza medidas reales (`ancho x fondo x alto cm`) sin inventar valores faltantes."""
    direct = _clean_space(raw_dim)
    if direct and direct.upper() not in _GENERIC_TEXT_PLACEHOLDERS:
        return direct[:120]

    parts: List[str] = []
    for raw_part in (width, depth, height):
        txt = _clean_space(raw_part)
        if not txt or txt.upper() in _GENERIC_TEXT_PLACEHOLDERS:
            continue
        m = _CM_NUM_RE.search(txt)
        if m:
            num_str = m.group(1).replace(",", ".")
            if num_str.endswith(".0"):
                num_str = num_str[:-2]
            parts.append(num_str)
    if len(parts) >= 2:
        return f"{' x '.join(parts)} cm"
    if len(parts) == 1:
        return f"{parts[0]} cm"
    return ""


def _clean_model_name(raw: Any) -> str:
    txt = _clean_space(raw)
    if not txt:
        return ""
    up = txt.upper()
    if up in _GENERIC_TEXT_PLACEHOLDERS:
        return ""
    if up.startswith(("DESC-", "DESC ", "DESCONTINUADO")):
        return ""
    return txt[:120]


def _extract_drive_file_id(url: Any) -> Optional[str]:
    txt = _clean_space(url)
    if not txt:
        return None
    for pat in _DRIVE_ID_PATTERNS:
        m = pat.search(txt)
        if m:
            fid = m.group(1).strip()
            if _DRIVE_ID_RE.fullmatch(fid):
                return fid
    return None


def _title_tag_value(raw: Any) -> str:
    txt = _clean_space(raw)
    if not txt:
        return ""
    up = txt.upper()
    if up in _GENERIC_TEXT_PLACEHOLDERS:
        return ""
    if len(txt) > 64:
        return ""
    # Conservar mayúsculas solo si es código corto; de lo contrario formato limpio
    words = txt.split(" ")
    formatted: List[str] = []
    for w in words:
        if len(w) <= 2 and w.isalpha():
            formatted.append(w.lower() if w.lower() in ("de", "en", "el", "la", "al", "y", "o") else w.upper())
        elif any(ch.isdigit() for ch in w):
            formatted.append(w.upper())
        else:
            formatted.append(w.capitalize())
    if formatted:
        formatted[0] = formatted[0][0].upper() + formatted[0][1:]
    return " ".join(formatted)


def _merge_characteristics(
    existing: List[str],
    *,
    fabric: Any = None,
    fabric_color: Any = None,
    wood: Any = None,
    wood_finish: Any = None,
    finish_label: Any = None,
) -> List[str]:
    """Construye lista limpia y deduplicada de características reales (Tela, Color, Madera, Acabado)."""
    seen_lower = {c.lower() for c in existing}
    out = list(existing)

    def _add(prefix: str, raw_val: Any) -> None:
        val = _title_tag_value(raw_val)
        if not val:
            return
        tag = f"{prefix}: {val}"
        if tag.lower() not in seen_lower:
            seen_lower.add(tag.lower())
            out.append(tag)

    fab_clean = _clean_space(fabric).upper()
    col_clean = _clean_space(fabric_color).upper()
    if fab_clean and fab_clean not in _GENERIC_TEXT_PLACEHOLDERS and fab_clean != col_clean:
        _add("Tela", fabric)
    _add("Color", fabric_color)
    _add("Madera", wood)
    _add("Acabado", wood_finish)
    if finish_label:
        fl_up = _clean_space(finish_label).upper()
        if fl_up and fl_up not in _GENERIC_TEXT_PLACEHOLDERS and fl_up != fab_clean and fl_up != _clean_space(wood_finish).upper():
            _add("Acabado", finish_label)
    return out


class MCPRepositorioReadOnlyClient:
    """Cliente 100% SOLO LECTURA en RAM para `ikerreyna3942-debug/MCP-REPOCITORIO` (rama `main`)."""

    def __init__(
        self,
        owner: str = MCP_REPO_OWNER,
        repo: str = MCP_REPO_NAME,
        branch: str = MCP_REPO_BRANCH,
        ttl_seconds: int = MCP_CACHE_TTL_SECONDS,
    ) -> None:
        self.owner = owner
        self.repo = repo
        self.branch = branch
        self.ttl_seconds = ttl_seconds
        self.raw_base_url = f"https://raw.githubusercontent.com/{self.owner}/{self.repo}/{self.branch}"
        self.allowed_photos_prefix = f"{self.raw_base_url}/fotos/"
        self._lock = threading.RLock()
        self._http_lock = threading.Lock()
        self._session = requests.Session()
        self._session.headers.update({"User-Agent": "CREATA-Panel-Maestro-MCP-ReadOnly/1.0"})
        adapter = HTTPAdapter(pool_connections=4, pool_maxsize=8)
        self._session.mount("https://", adapter)

        # Caché 100% en RAM (ETag por archivo + catálogo parseado)
        self._file_etags: Dict[str, str] = {}
        self._file_texts: Dict[str, str] = {}
        self._cached_catalog: Optional[Dict[str, Any]] = None
        self._last_sync_ts: float = 0.0
        self._last_sync_iso: Optional[str] = None
        self._last_error: Optional[str] = None

    def _validate_mcp_raw_photo_url(self, raw_url: Any) -> Optional[str]:
        txt = _clean_space(raw_url)
        if not txt:
            return None
        if txt.startswith(self.allowed_photos_prefix):
            return txt
        # Aceptar rutas relativas `fotos/...` del propio repositorio
        if txt.startswith("fotos/") and ".." not in txt:
            return f"{self.raw_base_url}/{txt}"
        return None

    def _fetch_raw_text(self, rel_path: str, timeout: float = MCP_DEFAULT_TIMEOUT_SEC) -> Optional[str]:
        """Descarga en RAM vía HTTPS GET con soporte ETag (`If-None-Match`). Cero copias en disco."""
        if not ALLOWED_MCP_READONLY:
            raise PermissionError("El conector MCP-REPOCITORIO opera estrictamente en solo lectura.")
        url = f"{self.raw_base_url}/{rel_path.lstrip('/')}"
        headers: Dict[str, str] = {}
        with self._lock:
            etag = self._file_etags.get(rel_path)
            cached_txt = self._file_texts.get(rel_path)
        if etag and cached_txt is not None:
            headers["If-None-Match"] = etag

        eff_timeout = min(float(timeout), MCP_DEFAULT_TIMEOUT_SEC) if timeout and float(timeout) > 0 else MCP_DEFAULT_TIMEOUT_SEC
        with self._http_lock:
            resp = self._session.get(url, headers=headers, timeout=eff_timeout)
        if resp.status_code == 304 and cached_txt is not None:
            return cached_txt
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code} leyendo {rel_path}")
        text = resp.text
        new_etag = resp.headers.get("ETag")
        with self._lock:
            if new_etag:
                self._file_etags[rel_path] = new_etag
            self._file_texts[rel_path] = text
        return text

    @staticmethod
    def _ensure_sku_entry(by_sku: Dict[str, Dict[str, Any]], raw_sku: Any) -> Optional[Dict[str, Any]]:
        sku = _clean_space(raw_sku).upper()
        if not sku or len(sku) < 3 or " " in sku:
            return None
        entry = by_sku.get(sku)
        if entry is None:
            entry = {
                "sku": sku,
                "dimensions": "",
                "cbm": None,
                "model_name": "",
                "collection_name": "",
                "characteristics": [],
                "set_number": None,
                "set_role": None,
                "set_qty_per_set": 1,
                "is_modular": False,
                "modular_typical_config": None,
                "cost_with_iva": None,
                "list_price_with_iva": None,
                "product_photo_url": None,
                "finish_photo_url": None,
                "product_drive_file_id": None,
                "finish_drive_file_id": None,
                "gallery_urls": [],
                "sources": [],
            }
            by_sku[sku] = entry
        return entry

    @staticmethod
    def _add_source(entry: Dict[str, Any], src: str) -> None:
        if src not in entry["sources"]:
            entry["sources"].append(src)

    @staticmethod
    def _add_gallery_url(entry: Dict[str, Any], url: Optional[str]) -> None:
        if url and url not in entry["gallery_urls"]:
            entry["gallery_urls"].append(url)

    def _merge_cost_and_price(self, entry: Dict[str, Any], raw_cost: Any, raw_price: Any) -> None:
        """Registra costo y precio de lista (con IVA) SOLO cuando no son ambiguos.

        En `admin-sku-db-1.js`, algunas entradas solo traen `price` (que en realidad es costo con IVA),
        y en `admin-sku-db-2.js` algunas copian `cost` dentro de `price` (`price == cost`).
        Por eso:
        - `cost_with_iva`: solo cuando existe `raw_cost > 0`.
        - `list_price_with_iva`: solo cuando existe `raw_cost > 0` Y `raw_price > raw_cost * 1.05`.
        """
        c_val = _parse_money(raw_cost)
        p_val = _parse_money(raw_price)
        if c_val is not None and entry["cost_with_iva"] is None:
            entry["cost_with_iva"] = c_val
        if c_val is not None and p_val is not None and p_val > (c_val * 1.05):
            if entry["list_price_with_iva"] is None:
                entry["list_price_with_iva"] = p_val

    def _absorb_media_urls(self, entry: Dict[str, Any], *, hero: Any = None, swatch: Any = None, gallery: Any = None) -> None:
        # Foto de producto (raw.githubusercontent.com)
        hero_url = self._validate_mcp_raw_photo_url(hero)
        if hero_url:
            if not entry["product_photo_url"]:
                entry["product_photo_url"] = hero_url
            self._add_gallery_url(entry, hero_url)

        if isinstance(gallery, dict):
            for gk in ("hero", "ambiente", "view1", "view2", "view3", "view4"):
                gu = self._validate_mcp_raw_photo_url(gallery.get(gk))
                if gu:
                    if not entry["product_photo_url"]:
                        entry["product_photo_url"] = gu
                    self._add_gallery_url(entry, gu)
            for gk in ("finish", "fabric"):
                raw_f = gallery.get(gk)
                fu = self._validate_mcp_raw_photo_url(raw_f)
                if fu:
                    if not entry["finish_photo_url"]:
                        entry["finish_photo_url"] = fu
                    self._add_gallery_url(entry, fu)
                else:
                    fid = _extract_drive_file_id(raw_f)
                    if fid and not entry["finish_drive_file_id"]:
                        entry["finish_drive_file_id"] = fid
            fin_list = gallery.get("finishes")
            if isinstance(fin_list, list):
                for raw_f in fin_list:
                    fu = self._validate_mcp_raw_photo_url(raw_f)
                    if fu:
                        if not entry["finish_photo_url"]:
                            entry["finish_photo_url"] = fu
                        self._add_gallery_url(entry, fu)
                    else:
                        fid = _extract_drive_file_id(raw_f)
                        if fid and not entry["finish_drive_file_id"]:
                            entry["finish_drive_file_id"] = fid

        # Swatch / tela / acabado
        if swatch:
            su = self._validate_mcp_raw_photo_url(swatch)
            if su:
                if not entry["finish_photo_url"]:
                    entry["finish_photo_url"] = su
                self._add_gallery_url(entry, su)
            else:
                fid = _extract_drive_file_id(swatch)
                if fid and not entry["finish_drive_file_id"]:
                    entry["finish_drive_file_id"] = fid

    def fetch_mcp_catalog(self, *, force: bool = False, timeout: float = MCP_DEFAULT_TIMEOUT_SEC) -> Dict[str, Any]:
        """Lee y parsea en RAM los datos de catálogo/fotos solicitados de `MCP-REPOCITORIO`."""
        with self._lock:
            if (
                not force
                and self._cached_catalog is not None
                and (time.time() - self._last_sync_ts) < self.ttl_seconds
            ):
                return self._cached_catalog

        by_sku: Dict[str, Dict[str, Any]] = {}
        salas_out: Dict[str, List[Dict[str, Any]]] = {}
        file_errors: List[str] = []
        source_counts: Dict[str, int] = {
            "admin_data_records": 0,
            "admin_sku_db_records": 0,
            "admin_salas_sets": 0,
            "admin_salas_modules": 0,
            "creata_finishes_skus": 0,
            "inventario_data_rows": 0,
        }

        # ------------------------------------------------------------------
        # 1. admin-data-1.js + admin-data-2.js (medidas, CBM, variantes, fotos)
        # ------------------------------------------------------------------
        for fn, pat in (
            ("admin-data-1.js", r"window\.ADMIN_RAW_P1\s*=\s*"),
            ("admin-data-2.js", r"window\.ADMIN_RAW_P2\s*=\s*"),
        ):
            try:
                txt = self._fetch_raw_text(fn, timeout=timeout)
                records = _extract_json_after_assignment(txt or "", pat)
                if not isinstance(records, list):
                    continue
                for rec in records:
                    if not isinstance(rec, dict) or rec.get("archived"):
                        continue
                    source_counts["admin_data_records"] += 1
                    rec_model = _clean_model_name(rec.get("model_name"))
                    rec_dim = _format_dimensions(rec.get("width"), rec.get("depth"), rec.get("height"))
                    rec_cbm = _parse_cbm(rec.get("volume"))

                    # Registro padre si trae SKU válido
                    parent_skus = [rec.get("sku"), rec.get("id")]
                    for psk in parent_skus:
                        ent = self._ensure_sku_entry(by_sku, psk)
                        if not ent:
                            continue
                        self._add_source(ent, "admin_data")
                        if rec_dim and not ent["dimensions"]:
                            ent["dimensions"] = rec_dim
                        if rec_cbm is not None and ent["cbm"] is None:
                            ent["cbm"] = rec_cbm
                        if rec_model and not ent["model_name"]:
                            ent["model_name"] = rec_model
                        self._merge_cost_and_price(ent, rec.get("cost"), rec.get("price"))

                    # Variantes con SKU específico, foto hero y finish/swatch
                    for var in rec.get("variants") or []:
                        if not isinstance(var, dict):
                            continue
                        v_sku = var.get("sku") or rec.get("sku") or rec.get("id")
                        ent = self._ensure_sku_entry(by_sku, v_sku)
                        if not ent:
                            continue
                        self._add_source(ent, "admin_data")
                        v_dim = _format_dimensions(
                            var.get("width") or rec.get("width"),
                            var.get("depth") or rec.get("depth"),
                            var.get("height") or rec.get("height"),
                        )
                        v_cbm = _parse_cbm(var.get("volume") or rec.get("volume"))
                        if v_dim and not ent["dimensions"]:
                            ent["dimensions"] = v_dim
                        if v_cbm is not None and ent["cbm"] is None:
                            ent["cbm"] = v_cbm
                        if rec_model and not ent["model_name"]:
                            ent["model_name"] = rec_model
                        ent["characteristics"] = _merge_characteristics(
                            ent["characteristics"],
                            finish_label=var.get("color_label"),
                        )
                        self._merge_cost_and_price(
                            ent,
                            var.get("cost") if var.get("cost") is not None else rec.get("cost"),
                            var.get("price") if var.get("price") is not None else rec.get("price"),
                        )
                        self._absorb_media_urls(
                            ent,
                            hero=var.get("hero_b64"),
                            swatch=var.get("swatch_img"),
                            gallery=var.get("gallery"),
                        )
            except Exception as exc:
                file_errors.append(f"{fn}: {type(exc).__name__}")

        # ------------------------------------------------------------------
        # 2. admin-sku-db-1.js + admin-sku-db-2.js (medidas, CBM, acabados, swatch)
        # ------------------------------------------------------------------
        for fn, pat in (
            ("admin-sku-db-1.js", r"window\.ADMIN_SKU_DB_P1\s*=\s*"),
            ("admin-sku-db-2.js", r"window\.ADMIN_SKU_DB_P2\s*=\s*"),
        ):
            try:
                txt = self._fetch_raw_text(fn, timeout=timeout)
                mapping = _extract_json_after_assignment(txt or "", pat)
                if not isinstance(mapping, dict):
                    continue
                for raw_key, rec in mapping.items():
                    if not isinstance(rec, dict):
                        continue
                    source_counts["admin_sku_db_records"] += 1
                    sku_cand = rec.get("sku") or rec.get("id") or raw_key
                    ent = self._ensure_sku_entry(by_sku, sku_cand)
                    if not ent:
                        continue
                    self._add_source(ent, "admin_sku_db")
                    dim = _format_dimensions(rec.get("width"), rec.get("depth"), rec.get("height"))
                    cbm = _parse_cbm(rec.get("volume"))
                    model = _clean_model_name(rec.get("model_name"))
                    if dim and not ent["dimensions"]:
                        ent["dimensions"] = dim
                    if cbm is not None and ent["cbm"] is None:
                        ent["cbm"] = cbm
                    if model and not ent["model_name"]:
                        ent["model_name"] = model
                    if rec.get("finish_name"):
                        ent["characteristics"] = _merge_characteristics(
                            ent["characteristics"],
                            finish_label=rec.get("finish_name"),
                        )
                    self._merge_cost_and_price(ent, rec.get("cost"), rec.get("price"))
                    self._absorb_media_urls(ent, swatch=rec.get("swatch_img"))
            except Exception as exc:
                file_errors.append(f"{fn}: {type(exc).__name__}")

        # ------------------------------------------------------------------
        # 3. creata-finishes.js (mapa limpio de 2ª foto de tela/acabado por SKU)
        # ------------------------------------------------------------------
        try:
            fin_txt = self._fetch_raw_text("creata-finishes.js", timeout=timeout)
            fin_map = _extract_json_after_assignment(fin_txt or "", r"window\.CREATA_FINISH_BY_KEY\s*=\s*")
            if isinstance(fin_map, dict):
                for raw_sku, fin_obj in fin_map.items():
                    if not isinstance(fin_obj, dict):
                        continue
                    ent = self._ensure_sku_entry(by_sku, raw_sku)
                    if not ent:
                        continue
                    source_counts["creata_finishes_skus"] += 1
                    self._add_source(ent, "creata_finishes")
                    label = _clean_space(fin_obj.get("label"))
                    if label:
                        ent["characteristics"] = _merge_characteristics(
                            ent["characteristics"],
                            finish_label=label,
                        )
                    self._absorb_media_urls(ent, swatch=fin_obj.get("img"))
        except Exception as exc:
            file_errors.append(f"creata-finishes.js: {type(exc).__name__}")

        # ------------------------------------------------------------------
        # 4. admin-salas.js (`KNOWN_SALA_MODULES` — sets/modulares de salas)
        # ------------------------------------------------------------------
        try:
            salas_txt = self._fetch_raw_text("admin-salas.js", timeout=timeout)
            salas_raw = _extract_json_after_assignment(salas_txt or "", r"const\s+KNOWN_SALA_MODULES\s*=\s*")
            if isinstance(salas_raw, dict):
                for sala_code, mods in salas_raw.items():
                    if not isinstance(mods, list) or not mods:
                        continue
                    set_code = _clean_space(sala_code).upper()
                    if not set_code:
                        continue
                    source_counts["admin_salas_sets"] += 1
                    typical_cfg: List[Dict[str, Any]] = []
                    clean_mods: List[Dict[str, Any]] = []
                    for mod in mods:
                        if not isinstance(mod, dict):
                            continue
                        m_sku = _clean_space(mod.get("sku")).upper()
                        if not m_sku:
                            continue
                        m_role = _clean_space(mod.get("name"))[:120]
                        try:
                            m_qty = max(1, int(mod.get("qty") or mod.get("sheetQty") or 1))
                        except (TypeError, ValueError):
                            m_qty = 1
                        m_opt = bool(mod.get("optional"))
                        m_dim = _format_dimensions(mod.get("width"), mod.get("depth"), mod.get("height"))
                        typical_cfg.append(
                            {
                                "sku": m_sku,
                                "role": m_role,
                                "qty": m_qty,
                                "optional": m_opt,
                            }
                        )
                        clean_mods.append(
                            {
                                "sku": m_sku,
                                "role": m_role,
                                "qty": m_qty,
                                "optional": m_opt,
                                "dimensions": m_dim,
                            }
                        )
                    if not clean_mods:
                        continue
                    salas_out[set_code] = clean_mods
                    for cm in clean_mods:
                        ent = self._ensure_sku_entry(by_sku, cm["sku"])
                        if not ent:
                            continue
                        source_counts["admin_salas_modules"] += 1
                        self._add_source(ent, "admin_salas")
                        ent["set_number"] = set_code
                        ent["set_role"] = cm["role"] or ent["set_role"]
                        ent["set_qty_per_set"] = cm["qty"]
                        ent["is_modular"] = True
                        ent["modular_typical_config"] = typical_cfg
                        if cm["dimensions"] and not ent["dimensions"]:
                            ent["dimensions"] = cm["dimensions"]
        except Exception as exc:
            file_errors.append(f"admin-salas.js: {type(exc).__name__}")

        # ------------------------------------------------------------------
        # 5. inventario-data-1..3.js (`CREATA_INV_GZ` — medidas, tela/color/madera/acabado,
        #    Drive file_id de foto y precio de lista con IVA como respaldo;
        #    EXCLUYE stocks estáticos col[15] y tiempos entrega con buffer col[14]/col[20])
        # ------------------------------------------------------------------
        try:
            inv_b64_chunks: List[str] = []
            for part_idx in (1, 2, 3):
                part_txt = self._fetch_raw_text(f"inventario-data-{part_idx}.js", timeout=timeout)
                inv_b64_chunks.extend(re.findall(r'"([A-Za-z0-9+/=]+)"', part_txt or ""))
            if inv_b64_chunks:
                cols = json.loads(_safe_gzip_decompress(base64.b64decode("".join(inv_b64_chunks))).decode("utf-8"))
                if isinstance(cols, list) and len(cols) >= 17 and isinstance(cols[0], list):
                    row_count = len(cols[0])
                    source_counts["inventario_data_rows"] = row_count
                    for i in range(row_count):
                        ent = self._ensure_sku_entry(by_sku, cols[0][i])
                        if not ent:
                            continue
                        self._add_source(ent, "inventario_data")

                        # col[2]: model_name (solo si no es DESC-* y aún vacío)
                        if not ent["model_name"] and i < len(cols[2]):
                            m_clean = _clean_model_name(cols[2][i])
                            if m_clean:
                                ent["model_name"] = m_clean

                        # col[12]: dimensions reales (medidas de catálogo)
                        if not ent["dimensions"] and i < len(cols[12]):
                            d_clean = _format_dimensions(raw_dim=cols[12][i])
                            if d_clean:
                                ent["dimensions"] = d_clean

                        # col[7..10]: Tela, Color tela, Madera, Acabado madera reales
                        ent["characteristics"] = _merge_characteristics(
                            ent["characteristics"],
                            fabric=cols[7][i] if i < len(cols[7]) else None,
                            fabric_color=cols[8][i] if i < len(cols[8]) else None,
                            wood=cols[9][i] if i < len(cols[9]) else None,
                            wood_finish=cols[10][i] if i < len(cols[10]) else None,
                        )

                        # col[5]: Google Drive file_id de foto de producto (solo en RAM)
                        if not ent["product_drive_file_id"] and i < len(cols[5]):
                            pfid = _extract_drive_file_id(cols[5][i])
                            if pfid:
                                ent["product_drive_file_id"] = pfid

                        # col[16]: Precio de lista con IVA (verificado 1.16x vs SMueblería en 4,119 SKUs)
                        if ent["list_price_with_iva"] is None and i < len(cols[16]):
                            lp_iva = _parse_money(cols[16][i])
                            if lp_iva is not None:
                                ent["list_price_with_iva"] = lp_iva
        except Exception as exc:
            file_errors.append(f"inventario-data-1..3.js: {type(exc).__name__}")

        # Construir índice compacto (sin guiones/espacios) solo cuando es inequívoco
        compact_index: Dict[str, str] = {}
        ambiguous_compact: set[str] = set()
        for sk in by_sku:
            comp = re.sub(r"[^A-Z0-9]", "", sk)
            if not comp:
                continue
            if comp in compact_index and compact_index[comp] != sk:
                ambiguous_compact.add(comp)
            else:
                compact_index[comp] = sk
        for amb in ambiguous_compact:
            compact_index.pop(amb, None)

        now = time.time()
        now_iso_str = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))

        stats = {
            **source_counts,
            "total_skus": len(by_sku),
            "skus_with_dimensions": sum(1 for v in by_sku.values() if v["dimensions"]),
            "skus_with_cbm": sum(1 for v in by_sku.values() if v["cbm"] is not None),
            "skus_with_model_name": sum(1 for v in by_sku.values() if v["model_name"]),
            "skus_with_characteristics": sum(1 for v in by_sku.values() if v["characteristics"]),
            "skus_with_modular_set": sum(1 for v in by_sku.values() if v["set_number"]),
            "skus_with_product_photo_url": sum(1 for v in by_sku.values() if v["product_photo_url"]),
            "skus_with_product_drive_id": sum(1 for v in by_sku.values() if v["product_drive_file_id"]),
            "skus_with_finish_photo_url": sum(1 for v in by_sku.values() if v["finish_photo_url"]),
            "skus_with_finish_drive_id": sum(1 for v in by_sku.values() if v["finish_drive_file_id"]),
            "skus_with_cost_iva": sum(1 for v in by_sku.values() if v["cost_with_iva"] is not None),
            "skus_with_list_price_iva": sum(1 for v in by_sku.values() if v["list_price_with_iva"] is not None),
        }

        payload = {
            "readonly": ALLOWED_MCP_READONLY,
            "zero_disk_copies": True,
            "repo": f"{self.owner}/{self.repo}",
            "branch": self.branch,
            "included_files": list(MCP_INCLUDED_FILES),
            "excluded_out_of_scope": list(MCP_EXCLUDED_OUT_OF_SCOPE),
            "last_sync_at": now_iso_str,
            "errors": file_errors,
            "stats": stats,
            "salas": salas_out,
            "by_sku": by_sku,
            "compact_index": compact_index,
        }

        with self._lock:
            self._cached_catalog = payload
            self._last_sync_ts = now
            self._last_sync_iso = now_iso_str
            self._last_error = "; ".join(file_errors) if file_errors else None
        return payload

    def get_mcp_status(self) -> Dict[str, Any]:
        with self._lock:
            cached = self._cached_catalog
            stats = (cached or {}).get("stats") or {}
            last_err = self._last_error
            last_sync = self._last_sync_iso
        return {
            "name": "GitHub MCP-REPOCITORIO (enriquecimiento catálogo/fotos en RAM)",
            "mode": "solo_lectura_ram",
            "readonly": ALLOWED_MCP_READONLY,
            "zero_disk_copies": True,
            "writes_blocked": True,
            "repo": f"{self.owner}/{self.repo}",
            "branch": self.branch,
            "included_files": list(MCP_INCLUDED_FILES),
            "excluded_out_of_scope": list(MCP_EXCLUDED_OUT_OF_SCOPE),
            "status": "conectado" if stats.get("total_skus", 0) > 0 else ("error" if last_err else "listo"),
            "last_sync_at": last_sync,
            "last_error": last_err,
            "total_skus": int(stats.get("total_skus", 0)),
            "skus_with_dimensions": int(stats.get("skus_with_dimensions", 0)),
            "skus_with_cbm": int(stats.get("skus_with_cbm", 0)),
            "skus_with_characteristics": int(stats.get("skus_with_characteristics", 0)),
            "skus_with_modular_set": int(stats.get("skus_with_modular_set", 0)),
            "skus_with_finish_photos": int(stats.get("skus_with_finish_photo_url", 0))
            + int(stats.get("skus_with_finish_drive_id", 0)),
            "skus_with_product_drive_id": int(stats.get("skus_with_product_drive_id", 0)),
        }


_DEFAULT_MCP_CLIENT: Optional[MCPRepositorioReadOnlyClient] = None
_DEFAULT_MCP_LOCK = threading.Lock()


def get_mcp_repositorio_client() -> MCPRepositorioReadOnlyClient:
    global _DEFAULT_MCP_CLIENT
    with _DEFAULT_MCP_LOCK:
        if _DEFAULT_MCP_CLIENT is None:
            _DEFAULT_MCP_CLIENT = MCPRepositorioReadOnlyClient()
        return _DEFAULT_MCP_CLIENT


def fetch_mcp_catalog(*, force: bool = False, timeout: float = MCP_DEFAULT_TIMEOUT_SEC) -> Dict[str, Any]:
    """Atajo de módulo para leer el catálogo enriquecido en RAM desde `MCP-REPOCITORIO`."""
    return get_mcp_repositorio_client().fetch_mcp_catalog(force=force, timeout=timeout)


def get_mcp_status() -> Dict[str, Any]:
    """Atajo de módulo para consultar el estado técnico del conector `MCP-REPOCITORIO`."""
    return get_mcp_repositorio_client().get_mcp_status()
