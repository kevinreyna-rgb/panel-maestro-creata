"""Indexador automático 100% SOLO LECTURA de fotos de productos y telas/acabados.

Prioridad de resolución (100% SOLO LECTURA, cero copias/creación/borrado en disco):
1. FUENTE PRINCIPAL — Google Drive API v3 (`Cotizacipón`, carpeta `1OZIssxbDxu001aO_iLeyvWHaHnWlqDmg`):
   - Scope estricto `https://www.googleapis.com/auth/drive.readonly` (0 escrituras en Drive, 0 copias en disco).
   - Activa tanto en local como en nube/Codespaces/Render siempre que existan credenciales Google.
   - Prioriza empate por SKU exacto, SKU normalizado/compacto, SKU sin prefijo `INV-`/`INV_`, prefijo SKU ≥ 8,
     y finalmente nombre normalizado / palabras ancla; distingue foto de producto y foto de tela/acabado.
   - Devuelve URL relativa `/api/photos/drive/<file_id>` servida como miniatura WebP/JPEG en RAM (caché LRU).
2. FUENTE SECUNDARIA (por slot independiente: foto de producto y 2ª foto de tela/acabado) —
   `ikerreyna3942-debug/MCP-REPOCITORIO` (rama `main`, 100% en RAM vía HTTPS GET, 0 copias):
   - Carpeta `fotos/` (`-hero`, `-ambiente`, `-view1..4`, `-finish`) y `admin-data-1..2.js` -> URL directa `raw.githubusercontent.com/...`.
   - Swatches de acabado (`creata-finishes.js` / `admin-sku-db-1..2.js`) y `file_id` de Drive en `inventario-data-1..3.js`
     -> `/api/photos/drive/<file_id>` en RAM cuando Drive está configurado.
   - Permite que un producto con foto principal en Drive `Cotizacipón` obtenga su 2ª foto de tela/acabado desde `MCP-REPOCITORIO`.
3. FALLBACK LOCAL — Carpeta local autorizada de SOLO LECTURA (únicamente cuando no hay credenciales Google):
   `G:\\Mi unidad\\DOC ANIPA\\Fotos general\\Informacion de fotos\\Cotizacipón`
   - Indexación únicamente en RAM (`os.scandir`, cero copias/archivos temporales en disco).
   - Devuelve URL relativa `/api/photos/local/<rel_path>` + `get_local_thumbnail_bytes()` en RAM.
"""

from __future__ import annotations

import io
import json
import os
import re
import threading
import time
import unicodedata
from collections import OrderedDict, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple
from urllib.parse import quote, unquote, urljoin, urlparse

import requests
from dotenv import dotenv_values
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import service_account
from PIL import Image, ImageOps
from requests.adapters import HTTPAdapter

GITHUB_OWNER = os.environ.get("PANEL_MAESTRO_PHOTOS_OWNER", "ikerreyna3942-debug")
GITHUB_REPO = os.environ.get("PANEL_MAESTRO_PHOTOS_REPO", "MCP-REPOCITORIO")
GITHUB_BRANCH = os.environ.get("PANEL_MAESTRO_PHOTOS_BRANCH", "main")
GITHUB_FOLDER_PREFIX = "fotos/"
DEFAULT_TTL_SECONDS = int(os.environ.get("PANEL_MAESTRO_PHOTOS_TTL_SEC", "300"))
LOCAL_SCAN_TTL_SECONDS = int(os.environ.get("PANEL_MAESTRO_LOCAL_PHOTOS_TTL_SEC", "900"))
DRIVE_SCAN_TTL_SECONDS = int(os.environ.get("PANEL_MAESTRO_DRIVE_PHOTOS_TTL_SEC", "900"))

DRIVE_READONLY_SCOPE = ["https://www.googleapis.com/auth/drive.readonly"]
DEFAULT_DRIVE_FOLDER_ID = "1OZIssxbDxu001aO_iLeyvWHaHnWlqDmg"
DRIVE_FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
MAX_DOWNLOAD_BYTES = 15 * 1024 * 1024
ALLOWED_GOOGLE_HOST_SUFFIXES: Tuple[str, ...] = (
    "googleapis.com",
    "googleusercontent.com",
    "google.com",
)
FINISH_STEM_RE = re.compile(
    r"(?:^|[\s_\-])(?:finish|swatch|muestra|textura)(?:$|[\s_\-\d])"
    r"|(?:[\-_]\s*(?:tela|acabado|madera|marmol|mármol|cubierta)(?:[\s_\-\d]*)$)"
    r"|(?:\s+-\s*(?:tela|acabado|madera|marmol|mármol|cubierta)\b)"
    r"|(?:\(\s*(?:tela|acabado|madera|marmol|mármol|cubierta|textura)\s*\))"
    r"|(?:\b(?:tela|acabado|textura)\s*$)"
    r"|(?:^\s*(?:muestra|acabado|textura)\s+(?:de\s+)?(?:tela|madera|marmol|mármol|cubierta)\b)",
    re.IGNORECASE,
)
MEDIA_SUFFIX_STRIP_RE = re.compile(
    r"(?:[\-_](?:hero|ambiente|finish|swatch|view\d+|tela|acabado|madera|marmol|mármol|cubierta|textura)(?:[\-_]\d+)?|\s*\(\d+\)|[\-_]\d{1,2})$",
    re.IGNORECASE,
)

SWATCH_FOLDER_TAGS: FrozenSet[str] = frozenset({"tela", "madera", "material", "tela_madera"})
SWATCH_COPY_STRIP_RE = re.compile(
    r"(?:\s*[\-_]?\s*copia(?:\s*\d+)?|\s*[\-_]?\s*copy(?:\s*\d+)?|\s*\(\d+\))\s*$",
    re.IGNORECASE,
)
SWATCH_SUPPLIER_SUFFIXES: Tuple[str, ...] = (
    "LUX FACTORY",
    "CASA AURA",
    "MOBEL INN",
    "KUDU DECORACION",
    "SKANOR INDUSTRIAS",
    "MILLET MUEBLES",
    "BLOQUE ART",
    "ARTE C",
    "ATX",
    "ARTEX",
    "SKANOR",
    "SKANO",
    "BARSA",
    "BLOQUEART",
    "CHAVOYA",
    "REVICA",
    "CASAAURA",
    "MOBELINN",
    "ARTC",
    "KUDU",
    "HANGKAI",
    "MILLET",
    "FUSION",
    "YOYO",
)

_PARENTS = Path(__file__).resolve().parents
ROOT_PROMOCION_ENV: Optional[Path] = (_PARENTS[2] / ".env") if len(_PARENTS) > 2 else None

LOCAL_FALLBACK_ROOT = Path(
    os.environ.get(
        "PANEL_MAESTRO_LOCAL_PHOTOS_DIR",
        r"G:\Mi unidad\DOC ANIPA\Fotos general\Informacion de fotos\Cotizacipón",
    )
)

IMAGE_EXTENSIONS = {".webp", ".jpg", ".jpeg", ".png"}
THUMBNAIL_MAX_SIZE = (360, 360)
THUMBNAIL_CACHE_MAX = 1024

PHOTO_PATH_RE = re.compile(
    r"^fotos/(.+?)-(hero|ambiente|finish|view\d+)(?:-(\d+))?\.(webp|jpg|jpeg|png)$",
    re.IGNORECASE,
)

PRODUCT_KIND_PRIORITY: Tuple[str, ...] = ("hero", "ambiente", "view1", "view2", "view3", "view4")
FINISH_KIND_PRIORITY: Tuple[str, ...] = ("finish",)


def is_trusted_google_drive_url(url: str) -> bool:
    """Valida que `url` sea HTTPS hacia `*.googleapis.com`, `*.googleusercontent.com` o `*.google.com`."""
    raw = str(url or "").strip()
    if not raw:
        return False
    parsed = urlparse(raw)
    if parsed.scheme.lower() != "https" or parsed.username or parsed.password:
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    return any(host == suf or host.endswith(f".{suf}") for suf in ALLOWED_GOOGLE_HOST_SUFFIXES)


def _read_response_bounded(resp: Any, max_bytes: int = MAX_DOWNLOAD_BYTES) -> Optional[bytes]:
    """Lee hasta `max_bytes` de una respuesta HTTP sin cargar payloads excesivos en memoria."""
    headers = getattr(resp, "headers", None) or {}
    cl_raw = headers.get("Content-Length") or headers.get("content-length")
    if cl_raw is not None:
        try:
            if int(cl_raw) > max_bytes:
                return None
        except (TypeError, ValueError):
            pass

    iter_fn = getattr(resp, "iter_content", None)
    if callable(iter_fn):
        buf = bytearray()
        for chunk in iter_fn(chunk_size=65536):
            if not chunk:
                continue
            buf.extend(chunk)
            if len(buf) > max_bytes:
                return None
        if buf:
            return bytes(buf)

    raw_content = getattr(resp, "content", None)
    if isinstance(raw_content, (bytes, bytearray)):
        if len(raw_content) > max_bytes:
            return None
        return bytes(raw_content)
    return b""


def build_local_api_url(rel_path: str) -> str:
    encoded = "/".join(quote(part, safe="") for part in str(rel_path or "").replace("\\", "/").split("/"))
    return f"/api/photos/local/{encoded}"


def build_drive_api_url(file_id: str) -> str:
    return f"/api/photos/drive/{quote(str(file_id or ''), safe='')}"


def _safe_dir_exists(path: Optional[Path]) -> bool:
    if path is None:
        return False
    try:
        return path.is_dir()
    except OSError:
        return False


def _safe_file_exists(path: Optional[Path]) -> bool:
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


def normalize_photo_key(raw_key: Optional[str]) -> str:
    """Normaliza una clave/SKU para empatarla con nombres de archivo en `fotos/`."""
    if not raw_key:
        return ""
    cleaned = str(raw_key).strip().lower()
    cleaned = re.sub(r"[\s_]+", "-", cleaned)
    cleaned = re.sub(r"[^a-z0-9\-]", "", cleaned)
    return cleaned


def compact_photo_key(raw_key: Optional[str]) -> str:
    return normalize_photo_key(raw_key).replace("-", "")


def _normalize_text(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text or "")
    ascii_text = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"[^A-Z0-9]+", " ", ascii_text.upper()).strip()


def classify_drive_folder_tag(folder_name: str, parent_tag: str = "") -> str:
    """Clasifica el nombre real de carpeta en Google Drive `Cotizacipón`, heredando `parent_tag` en subcarpetas."""
    norm = _normalize_text(folder_name)
    if not norm:
        return parent_tag
    clean = re.sub(r"^(?:\d+\s+)+", "", norm).strip()
    words = set(clean.split())
    if "TELA" in words and "MADERA" in words:
        return "tela_madera"
    if clean in ("TELAS", "TELA") or clean.startswith("TELAS "):
        return "tela"
    if clean in ("MADERAS", "MADERA") or clean.startswith("MADERAS "):
        return "madera"
    if clean in ("MATERIALES", "MATERIAL") or clean.startswith("MATERIALES "):
        return "material"
    if "PORTADAS" in words or "PORTADA" in words:
        return "portada"
    if "ARCHIVADAS" in words or "ARCHIVADA" in words or "ARCHIVADOS" in words:
        return "archivada"
    if "PRODUCTOS GENERALES" in clean:
        return "producto"
    return parent_tag


def _strip_swatch_supplier_suffix(norm_phrase: str) -> str:
    """Elimina un sufijo de proveedor común al final de un nombre de muestra dejando al menos 1 palabra."""
    cur = (norm_phrase or "").strip()
    if not cur:
        return ""
    for sup in SWATCH_SUPPLIER_SUFFIXES:
        suffix = f" {sup}"
        if cur.endswith(suffix):
            candidate = cur[: -len(suffix)].strip()
            if candidate:
                return candidate
    return cur


def _extract_swatch_index_keys(stem: str, folder_tag: str = "") -> Tuple[Set[str], Set[str]]:
    """Extrae `(exact_keys, clean_keys)` para `_drive_swatch_map` (sin `- copia` ni sufijos de proveedor)."""
    no_copy = SWATCH_COPY_STRIP_RE.sub("", str(stem or "").strip()).strip()
    exact_norm = _normalize_text(no_copy)
    if not exact_norm:
        return set(), set()

    exact_keys: Set[str] = {exact_norm}
    clean_keys: Set[str] = set()
    stripped = _strip_swatch_supplier_suffix(exact_norm)
    if stripped:
        clean_keys.add(stripped)
    no_pref = re.sub(r"^(?:TELA|MADERA|ACABADO|MATERIAL)\s+", "", stripped).strip()
    if no_pref:
        clean_keys.add(no_pref)

    if folder_tag == "tela_madera" or re.search(r"\s*[\-–—/]\s+", no_copy) or re.search(r"\s+[\-–—/]\s*", no_copy):
        parts = [p.strip() for p in re.split(r"\s*[\-–—/]\s*", no_copy) if p.strip()]
        if len(parts) == 2:
            p1_ex = _normalize_text(parts[0])
            p2_ex = _normalize_text(parts[1])
            p1_cl = re.sub(r"^(?:TELA|MADERA)\s+", "", _strip_swatch_supplier_suffix(p1_ex)).strip() or p1_ex
            p2_cl = re.sub(r"^(?:TELA|MADERA)\s+", "", _strip_swatch_supplier_suffix(p2_ex)).strip() or p2_ex
            if p1_ex and p2_ex:
                exact_keys.add(f"{p1_ex} {p2_ex}")
                exact_keys.add(f"{p2_ex} {p1_ex}")
            for a, b in ((p1_cl, p2_cl), (p2_cl, p1_cl), (p1_cl, p2_ex), (p1_ex, p2_cl)):
                if a and b:
                    clean_keys.add(f"{a} {b}")
    return exact_keys, clean_keys


def _strip_dims(norm_text: str) -> str:
    t = re.sub(r"\b\d+(?:\s*X\s*\d+)+\s*(?:CM|MM|M)?\b", " ", norm_text)
    t = re.sub(r"\b\d+\s*(?:CM|MM|PZAS?|PZS?)\b", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _is_finish_stem(stem: str) -> bool:
    """Detecta si el nombre del archivo corresponde a foto de tela/acabado/finish (evitando falsos positivos en descripciones)."""
    return bool(FINISH_STEM_RE.search(stem or ""))


def _extract_local_sku_keys(stem: str) -> Set[str]:
    cleaned = stem.strip().upper()
    if not cleaned:
        return set()
    candidates = [cleaned]
    if cleaned.startswith("INV-") or cleaned.startswith("INV_"):
        candidates.append(cleaned[4:].strip())
    stripped_suffix = MEDIA_SUFFIX_STRIP_RE.sub("", cleaned).strip(" -_")
    if stripped_suffix and stripped_suffix != cleaned:
        candidates.append(stripped_suffix)
        if stripped_suffix.startswith("INV-") or stripped_suffix.startswith("INV_"):
            candidates.append(stripped_suffix[4:].strip())

    keys: Set[str] = set()
    for base in candidates:
        if not base:
            continue
        if " " not in base:
            keys.add(base)
        for pattern in (r"[\s_\-]+", r"[\s_]+"):
            token = re.split(pattern, base, maxsplit=1)[0].strip()
            if token:
                keys.add(token)
        dash_token = base.split(" - ", 1)[0].strip()
        if dash_token and " " not in dash_token:
            keys.add(dash_token)
    return keys


def _extract_stem_name_forms(stem: str) -> Tuple[str, Set[str], FrozenSet[str]]:
    norm = _normalize_text(stem)
    if not norm:
        return "", set(), frozenset()
    nodims_keys: Set[str] = set()
    nd_full = _strip_dims(norm)
    if len(nd_full) >= 6:
        nodims_keys.add(nd_full)

    parts = norm.split()
    name_parts = (
        parts[1:]
        if len(parts) > 2
        and re.search(r"[A-Z]", parts[0])
        and re.search(r"\d", parts[0])
        and len(parts[0]) >= 5
        else parts
    )
    nd_nosku = _strip_dims(" ".join(name_parts))
    if len(nd_nosku) >= 6:
        nodims_keys.add(nd_nosku)
    word_set = frozenset(w for w in nd_nosku.split() if len(w) >= 2)
    return norm, nodims_keys, word_set


def _encode_thumbnail_in_ram(raw: bytes, max_size: Tuple[int, int]) -> Optional[Tuple[bytes, str]]:
    """Convierte bytes de imagen a miniatura WebP/JPEG estrictamente en RAM (cero disco)."""
    try:
        with Image.open(io.BytesIO(raw)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode == "P":
                img = img.convert("RGBA" if "transparency" in img.info else "RGB")
            elif img.mode == "LA":
                img = img.convert("RGBA")
            elif img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGB")
            img.thumbnail(max_size, Image.Resampling.LANCZOS)
            out = io.BytesIO()
            try:
                img.save(out, format="WEBP", quality=82, method=4)
                return (out.getvalue(), "image/webp")
            except Exception:
                out = io.BytesIO()
                img.convert("RGB").save(out, format="JPEG", quality=85)
                return (out.getvalue(), "image/jpeg")
    except Exception:
        return None


@dataclass(frozen=True)
class LocalPhotoEntry:
    rel_path: str  # POSIX relative path inside LOCAL_FALLBACK_ROOT
    stem: str
    file_size: int
    is_finish: bool


@dataclass(frozen=True)
class DrivePhotoEntry:
    file_id: str
    stem: str
    file_size: int
    width: int
    height: int
    thumbnail_url: str
    is_finish: bool
    folder_tag: str = ""


class GitHubPhotoIndex:
    """Índice en memoria (100% solo lectura): Prioridad 1 Google Drive Cotizacipón -> 2 Fallback local (si no hay credenciales Google)."""

    def __init__(
        self,
        owner: str = GITHUB_OWNER,
        repo: str = GITHUB_REPO,
        branch: str = GITHUB_BRANCH,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        local_fallback_dir: Optional[Path] = LOCAL_FALLBACK_ROOT,
    ):
        self.owner = owner
        self.repo = repo
        self.branch = branch
        self.ttl_seconds = max(30, int(ttl_seconds))
        self.local_fallback_dir = local_fallback_dir

        self._lock = threading.RLock()
        self._token_lock = threading.Lock()
        self._http_session = requests.Session()
        adapter = HTTPAdapter(pool_connections=12, pool_maxsize=12)
        self._http_session.mount("https://", adapter)
        self._http_session.mount("http://", adapter)

        # --- Prioridad 1: GitHub index ---
        self._etag: Optional[str] = None
        self._last_sync_ts: float = 0.0
        self._last_sync_iso: Optional[str] = None
        self._last_error: Optional[str] = None
        self._total_files: int = 0
        self._by_key: Dict[str, Dict[str, Tuple[int, str]]] = {}
        self._by_compact: Dict[str, str] = {}

        # --- Prioridad 2: Local Cotizacipón in-memory read-only index ---
        self._local_scanning: bool = False
        self._local_last_scan_ts: float = 0.0
        self._local_last_scan_iso: Optional[str] = None
        self._local_last_error: Optional[str] = None
        self._local_total_files: int = 0
        self._local_sku_map: Dict[str, List[LocalPhotoEntry]] = {}
        self._local_compact_map: Dict[str, List[LocalPhotoEntry]] = {}
        self._local_name_map: Dict[str, List[LocalPhotoEntry]] = {}
        self._local_nodims_map: Dict[str, List[LocalPhotoEntry]] = {}
        self._local_anchor_words: Dict[str, List[Tuple[FrozenSet[str], int, LocalPhotoEntry]]] = {}
        self._local_prefix8_map: Dict[str, List[Tuple[str, LocalPhotoEntry]]] = {}
        self._local_lookup_cache: Dict[Tuple[str, str], Tuple[Optional[LocalPhotoEntry], Optional[LocalPhotoEntry]]] = {}
        self._thumb_cache: OrderedDict[Tuple[str, int, int], Tuple[bytes, str]] = OrderedDict()

        # --- Prioridad 1 (PRINCIPAL): Google Drive (drive.readonly) en RAM ---
        self._drive_cfg_cache: Optional[Tuple[float, Dict[str, str], bool]] = None
        self._drive_creds = None
        self._drive_service = None
        self._drive_scanning: bool = False
        self._drive_scan_done_event = threading.Event()
        self._drive_scan_done_event.set()
        self._drive_last_scan_ts: float = 0.0
        self._drive_last_scan_iso: Optional[str] = None
        self._drive_last_error: Optional[str] = None
        self._drive_total_files: int = 0
        self._drive_folders_done: int = 0
        self._drive_by_file_id: Dict[str, DrivePhotoEntry] = {}
        self._drive_sku_map: Dict[str, List[DrivePhotoEntry]] = {}
        self._drive_compact_map: Dict[str, List[DrivePhotoEntry]] = {}
        self._drive_name_map: Dict[str, List[DrivePhotoEntry]] = {}
        self._drive_nodims_map: Dict[str, List[DrivePhotoEntry]] = {}
        self._drive_anchor_words: Dict[str, List[Tuple[FrozenSet[str], int, DrivePhotoEntry]]] = {}
        self._drive_prefix8_map: Dict[str, List[Tuple[str, DrivePhotoEntry]]] = {}
        self._drive_swatch_map: Dict[str, Dict[str, List[DrivePhotoEntry]]] = {}
        self._drive_swatch_clean_map: Dict[str, Dict[str, List[DrivePhotoEntry]]] = {}
        self._drive_lookup_cache: Dict[Tuple[str, str], Tuple[Optional[DrivePhotoEntry], Optional[DrivePhotoEntry]]] = {}
        self._drive_thumb_cache: OrderedDict[Tuple[str, int, int], Tuple[bytes, str]] = OrderedDict()

        # --- Prioridad 2 (COMPLEMENTO EN RAM): MCP-REPOCITORIO (fotos/ + finishes/swatches + Drive IDs) ---
        self._mcp_product_url_by_sku: Dict[str, str] = {}
        self._mcp_finish_url_by_sku: Dict[str, str] = {}
        self._mcp_gallery_by_sku: Dict[str, List[str]] = {}
        self._mcp_product_drive_by_sku: Dict[str, str] = {}
        self._mcp_finish_drive_by_sku: Dict[str, str] = {}
        self._mcp_compact_to_sku: Dict[str, str] = {}
        self._mcp_refs_last_sync_iso: Optional[str] = None

    @property
    def tree_api_url(self) -> str:
        return f"https://api.github.com/repos/{self.owner}/{self.repo}/git/trees/{self.branch}?recursive=1"

    def build_raw_url(self, rel_path: str) -> str:
        encoded = "/".join(quote(part, safe="") for part in rel_path.split("/"))
        return f"https://raw.githubusercontent.com/{self.owner}/{self.repo}/{self.branch}/{encoded}"

    @staticmethod
    def build_local_api_url(rel_path: str) -> str:
        encoded = "/".join(quote(part, safe="") for part in rel_path.replace("\\", "/").split("/"))
        return f"/api/photos/local/{encoded}"

    @staticmethod
    def build_drive_api_url(file_id: str) -> str:
        return f"/api/photos/drive/{quote(file_id, safe='')}"

    # ------------------------------------------------------------------
    # Prioridad 1: GitHub MCP-REPOCITORIO (solo lectura, ETag + TTL)
    # ------------------------------------------------------------------

    def _index_paths(self, paths: List[str]) -> None:
        by_key: Dict[str, Dict[str, Tuple[int, str]]] = {}
        by_compact: Dict[str, str] = {}
        count = 0
        for p in paths:
            if not p.startswith(GITHUB_FOLDER_PREFIX):
                continue
            m = PHOTO_PATH_RE.match(p)
            if not m:
                continue
            count += 1
            raw_k, kind, ts_str = m.group(1), m.group(2).lower(), m.group(3)
            norm_k = normalize_photo_key(raw_k)
            ts = int(ts_str) if ts_str else 0
            kind_map = by_key.setdefault(norm_k, {})
            prev = kind_map.get(kind)
            if prev is None or ts >= prev[0]:
                kind_map[kind] = (ts, p)
            by_compact[norm_k.replace("-", "")] = norm_k

        self._by_key = by_key
        self._by_compact = by_compact
        self._total_files = count

    def load_mcp_photo_references(self, mcp_catalog: Optional[Dict[str, Any]] = None) -> Dict[str, int]:
        """Carga en RAM las referencias de fotos y telas/acabados desde `MCP-REPOCITORIO` (0 copias en disco)."""
        data = mcp_catalog
        if data is None:
            try:
                from connectors.mcp_repositorio_readonly import fetch_mcp_catalog

                data = fetch_mcp_catalog(force=False)
            except Exception:
                return {"product_urls": 0, "finish_urls": 0, "product_drive_ids": 0, "finish_drive_ids": 0}

        by_sku = data.get("by_sku") if isinstance(data, dict) else None
        if not isinstance(by_sku, dict):
            return {"product_urls": 0, "finish_urls": 0, "product_drive_ids": 0, "finish_drive_ids": 0}

        prod_urls: Dict[str, str] = {}
        fin_urls: Dict[str, str] = {}
        gal_map: Dict[str, List[str]] = {}
        prod_drive: Dict[str, str] = {}
        fin_drive: Dict[str, str] = {}
        compact_map: Dict[str, str] = {}

        for raw_sku, rec in by_sku.items():
            if not isinstance(rec, dict):
                continue
            sk = str(raw_sku or "").strip().upper()
            if not sk:
                continue
            has_any = False
            if rec.get("product_photo_url"):
                prod_urls[sk] = str(rec["product_photo_url"])
                has_any = True
            if rec.get("finish_photo_url"):
                fin_urls[sk] = str(rec["finish_photo_url"])
                has_any = True
            if rec.get("gallery_urls"):
                gal_map[sk] = [str(u) for u in rec["gallery_urls"] if u]
                has_any = True
            pfid = rec.get("product_drive_file_id")
            if pfid and DRIVE_FILE_ID_RE.fullmatch(str(pfid)):
                prod_drive[sk] = str(pfid)
                has_any = True
            ffid = rec.get("finish_drive_file_id")
            if ffid and DRIVE_FILE_ID_RE.fullmatch(str(ffid)):
                fin_drive[sk] = str(ffid)
                has_any = True
            if has_any:
                comp = re.sub(r"[^A-Z0-9]", "", sk)
                if comp and comp not in compact_map:
                    compact_map[comp] = sk

        with self._lock:
            self._mcp_product_url_by_sku = prod_urls
            self._mcp_finish_url_by_sku = fin_urls
            self._mcp_gallery_by_sku = gal_map
            self._mcp_product_drive_by_sku = prod_drive
            self._mcp_finish_drive_by_sku = fin_drive
            self._mcp_compact_to_sku = compact_map
            self._mcp_refs_last_sync_iso = data.get("last_sync_at") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        return {
            "product_urls": len(prod_urls),
            "finish_urls": len(fin_urls),
            "product_drive_ids": len(prod_drive),
            "finish_drive_ids": len(fin_drive),
        }

    def sync_github_and_mcp_index(
        self,
        *,
        timeout: float = 12.0,
        force: bool = False,
        mcp_catalog: Optional[Dict[str, Any]] = None,
    ) -> Optional[bool]:
        """Sincroniza en RAM el árbol `fotos/` y referencias de `ikerreyna3942-debug/MCP-REPOCITORIO` (0 copias)."""
        not_modified: Optional[bool] = None
        with self._lock:
            tree_fresh = (
                not force
                and self._total_files > 0
                and (time.time() - self._last_sync_ts) < DEFAULT_TTL_SECONDS
            )

        if not tree_fresh:
            headers = {
                "Accept": "application/vnd.github+json",
                "User-Agent": "CREATA-Panel-Maestro/1.0",
            }
            token = os.environ.get("GITHUB_TOKEN")
            if token:
                headers["Authorization"] = f"Bearer {token}"
            with self._lock:
                if self._etag and not force:
                    headers["If-None-Match"] = self._etag

            try:
                resp = self._http_session.get(self.tree_api_url, headers=headers, timeout=timeout)
                now = time.time()
                now_str = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))

                if resp.status_code == 304:
                    with self._lock:
                        self._last_sync_ts = now
                        self._last_sync_iso = now_str
                        self._last_error = None
                    not_modified = True
                elif resp.status_code == 200:
                    data = resp.json()
                    paths = [
                        item["path"]
                        for item in data.get("tree", [])
                        if item.get("type") == "blob" and str(item.get("path", "")).startswith(GITHUB_FOLDER_PREFIX)
                    ]
                    with self._lock:
                        self._index_paths(paths)
                        self._etag = resp.headers.get("ETag") or self._etag
                        self._last_sync_ts = now
                        self._last_sync_iso = now_str
                        self._last_error = None
                    not_modified = False
                else:
                    with self._lock:
                        self._last_error = f"GitHub API HTTP {resp.status_code}"
                        self._last_sync_ts = now
            except Exception as exc:
                with self._lock:
                    self._last_error = f"Sin conexión a GitHub ({type(exc).__name__})"
                    self._last_sync_ts = time.time()

        # Cargar referencias de fotos y telas/acabados en RAM desde MCP-REPOCITORIO
        if mcp_catalog is not None:
            self.load_mcp_photo_references(mcp_catalog)
        else:
            with self._lock:
                has_mcp = bool(self._mcp_finish_drive_by_sku or self._mcp_product_drive_by_sku or self._mcp_product_url_by_sku)
            if force or not has_mcp:
                self.load_mcp_photo_references(None)

        return not_modified

    def sync_now(
        self,
        timeout: float = 12.0,
        *,
        include_local: bool = False,
        include_drive: bool = True,
        include_github: bool = True,
        force: bool = False,
        mcp_catalog: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Sincroniza en SOLO LECTURA las fuentes de fotos (0 copias en disco):
        1. Google Drive `Cotizacipón` (`1OZIssxbDxu001aO_iLeyvWHaHnWlqDmg`, scope `drive.readonly`).
        2. `ikerreyna3942-debug/MCP-REPOCITORIO` (`fotos/` + swatches/acabados + Drive IDs en RAM).
        3. Carpeta local `Cotizacipón` únicamente como fallback sin credenciales Google.
        """
        not_modified: Optional[bool] = None
        if include_drive and self.is_drive_configured():
            self.sync_drive_index(force=force)
        elif (include_local or not self.is_drive_configured()) and _safe_dir_exists(self.local_fallback_dir):
            self.sync_local_index(force=force)

        if include_github:
            not_modified = self.sync_github_and_mcp_index(
                timeout=timeout,
                force=force,
                mcp_catalog=mcp_catalog,
            )

        return self.get_status(not_modified=not_modified)

    def ensure_fresh(self) -> None:
        if self.is_drive_configured():
            with self._lock:
                stale = (time.time() - self._drive_last_scan_ts) > DRIVE_SCAN_TTL_SECONDS or not self._drive_total_files
            if stale:
                self.sync_drive_index()
        elif _safe_dir_exists(self.local_fallback_dir):
            with self._lock:
                stale = (time.time() - self._local_last_scan_ts) > LOCAL_SCAN_TTL_SECONDS or not self._local_total_files
            if stale:
                self.sync_local_index()

        with self._lock:
            gh_stale = (time.time() - self._last_sync_ts) > DEFAULT_TTL_SECONDS or not self._total_files
        if gh_stale:
            self.sync_github_and_mcp_index()

    # ------------------------------------------------------------------
    # Prioridad 2: Carpeta local Cotizacipón (solo lectura en memoria)
    # ------------------------------------------------------------------

    def sync_local_index(self, *, force: bool = False) -> Dict[str, Any]:
        """Escanea en SOLO LECTURA la carpeta `Cotizacipón` e indexa rutas en RAM (cero copias)."""
        if not _safe_dir_exists(self.local_fallback_dir):
            with self._lock:
                self._local_last_error = "Carpeta local no accesible"
            return self.get_status()

        with self._lock:
            if self._local_scanning:
                return self.get_status()
            if not force and self._local_total_files > 0 and (time.time() - self._local_last_scan_ts) < LOCAL_SCAN_TTL_SECONDS:
                return self.get_status()
            self._local_scanning = True

        try:
            root_str = str(self.local_fallback_dir.resolve())  # type: ignore[union-attr]
            sku_map: Dict[str, List[LocalPhotoEntry]] = defaultdict(list)
            compact_map: Dict[str, List[LocalPhotoEntry]] = defaultdict(list)
            name_map: Dict[str, List[LocalPhotoEntry]] = defaultdict(list)
            nodims_map: Dict[str, List[LocalPhotoEntry]] = defaultdict(list)
            anchor_words: Dict[str, List[Tuple[FrozenSet[str], int, LocalPhotoEntry]]] = defaultdict(list)
            prefix8_map: Dict[str, List[Tuple[str, LocalPhotoEntry]]] = defaultdict(list)
            total = 0

            stack = [root_str]
            while stack:
                cur_dir = stack.pop()
                try:
                    with os.scandir(cur_dir) as it:
                        for ent in it:
                            try:
                                if ent.is_dir(follow_symlinks=False):
                                    stack.append(ent.path)
                                    continue
                                if not ent.is_file(follow_symlinks=False):
                                    continue
                                name = ent.name
                                dot = name.rfind(".")
                                if dot <= 0 or name[dot:].lower() not in IMAGE_EXTENSIONS:
                                    continue
                                stem = name[:dot]
                                rel = os.path.relpath(ent.path, root_str).replace("\\", "/")
                                try:
                                    size = ent.stat(follow_symlinks=False).st_size
                                except OSError:
                                    size = 0
                                is_finish = _is_finish_stem(stem)
                                item = LocalPhotoEntry(
                                    rel_path=rel,
                                    stem=stem,
                                    file_size=size,
                                    is_finish=is_finish,
                                )
                                total += 1
                                stem_up = stem.strip().upper()
                                if len(stem_up) >= 8:
                                    prefix8_map[stem_up[:8]].append((stem_up, item))
                                for k in _extract_local_sku_keys(stem):
                                    sku_map[k].append(item)
                                    ck = re.sub(r"[^A-Z0-9]", "", k)
                                    if ck:
                                        compact_map[ck].append(item)
                                norm_name, nodims_keys, word_set = _extract_stem_name_forms(stem)
                                if norm_name:
                                    name_map[norm_name].append(item)
                                for nd in nodims_keys:
                                    nodims_map[nd].append(item)
                                if len(word_set) >= 3:
                                    anchor = max(word_set, key=len)
                                    anchor_words[anchor].append((word_set, len(word_set), item))
                            except OSError:
                                continue
                except OSError:
                    continue

            now = time.time()
            now_str = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
            with self._lock:
                self._local_sku_map = dict(sku_map)
                self._local_compact_map = dict(compact_map)
                self._local_name_map = dict(name_map)
                self._local_nodims_map = dict(nodims_map)
                self._local_anchor_words = dict(anchor_words)
                self._local_prefix8_map = dict(prefix8_map)
                self._local_total_files = total
                self._local_last_scan_ts = now
                self._local_last_scan_iso = now_str
                self._local_last_error = None
                self._local_lookup_cache.clear()
        except Exception as exc:
            with self._lock:
                self._local_last_error = f"{type(exc).__name__}: {str(exc)[:140]}"
        finally:
            with self._lock:
                self._local_scanning = False

        return self.get_status()

    def start_local_background_scan(self) -> None:
        """Lanza la indexación en memoria de `Cotizacipón` local en un hilo daemon no bloqueante."""
        if not _safe_dir_exists(self.local_fallback_dir):
            return
        with self._lock:
            if self._local_scanning or self._local_total_files > 0:
                return
        t = threading.Thread(target=self.sync_local_index, name="local-photo-indexer", daemon=True)
        t.start()

    def _pick_best_local(self, candidates: List[LocalPhotoEntry], *, prefer_finish: bool = False) -> Optional[LocalPhotoEntry]:
        if not candidates:
            return None
        filtered = [c for c in candidates if c.is_finish == prefer_finish]
        pool = filtered if filtered else ([] if prefer_finish else candidates)
        if not pool:
            return None
        return max(pool, key=lambda c: c.file_size)

    def _lookup_local_entry(
        self,
        sku: str,
        product_name: str = "",
    ) -> Tuple[Optional[LocalPhotoEntry], Optional[LocalPhotoEntry]]:
        """Busca en memoria (sin I/O de disco) la mejor foto producto y foto tela en `Cotizacipón`."""
        with self._lock:
            if not self._local_total_files:
                return None, None
            clave_up = (sku or "").strip().upper()
            norm_name = _normalize_text(product_name) if product_name else ""
            ckey = (clave_up, norm_name)
            if ckey in self._local_lookup_cache:
                return self._local_lookup_cache[ckey]

            candidates: List[LocalPhotoEntry] = list(self._local_sku_map.get(clave_up, []))
            if not candidates and clave_up and (clave_up.startswith("INV-") or clave_up.startswith("INV_")):
                candidates = list(self._local_sku_map.get(clave_up[4:].strip(), []))
            if not candidates and clave_up:
                comp = re.sub(r"[^A-Z0-9]", "", clave_up)
                candidates = list(self._local_compact_map.get(comp, []))
                if not candidates and comp.startswith("INV") and len(comp) > 3:
                    candidates = list(self._local_compact_map.get(comp[3:], []))
            if not candidates and len(clave_up) >= 8:
                bucket = self._local_prefix8_map.get(clave_up[:8])
                if bucket:
                    candidates = [ent for st, ent in bucket if st.startswith(clave_up)]
            if not candidates and clave_up:
                comp = re.sub(r"[^A-Z0-9]", "", clave_up)
                if len(comp) >= 8:
                    bucket = self._local_prefix8_map.get(comp[:8])
                    if bucket:
                        candidates = [ent for st, ent in bucket if re.sub(r"[^A-Z0-9]", "", st).startswith(comp)]
            if not candidates and norm_name:
                candidates = list(self._local_name_map.get(norm_name, []))
                if not candidates:
                    nd_name = _strip_dims(norm_name)
                    if nd_name:
                        candidates = list(self._local_nodims_map.get(nd_name, []))
                        if not candidates:
                            nm_words = frozenset(w for w in nd_name.split() if len(w) >= 2)
                            if len(nm_words) >= 3:
                                best_len = 0
                                best_assets: List[LocalPhotoEntry] = []
                                for word in nm_words:
                                    for st_words, st_len, ent in self._local_anchor_words.get(word, ()):
                                        if st_len < best_len:
                                            continue
                                        if st_words.issubset(nm_words):
                                            if st_len > best_len:
                                                best_len = st_len
                                                best_assets = [ent]
                                            else:
                                                best_assets.append(ent)
                                candidates = best_assets

            best_prod = self._pick_best_local(candidates, prefer_finish=False)
            best_fin = self._pick_best_local(candidates, prefer_finish=True)
            pair = (best_prod, best_fin)
            self._local_lookup_cache[ckey] = pair
            return pair

    # ------------------------------------------------------------------
    # Prioridad 3: Google Drive (drive.readonly) en RAM para nube/Render
    # ------------------------------------------------------------------

    def _resolve_drive_config(self) -> Dict[str, str]:
        now = time.monotonic()
        cached = self._drive_cfg_cache
        if cached is not None and (now - cached[0]) < 30.0:
            return cached[1]
        cfg = {
            "folder_id": os.getenv("COTIZACION_DRIVE_FOLDER_ID", "").strip(),
            "sa_json": os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip(),
            "sa_path": os.getenv("GOOGLE_SERVICE_ACCOUNT_PATH", "").strip(),
        }
        if (not cfg["folder_id"] or not (cfg["sa_json"] or cfg["sa_path"])) and _safe_file_exists(ROOT_PROMOCION_ENV):
            env_vals = dotenv_values(str(ROOT_PROMOCION_ENV))
            cfg["folder_id"] = cfg["folder_id"] or (env_vals.get("COTIZACION_DRIVE_FOLDER_ID") or "").strip()
            cfg["sa_json"] = cfg["sa_json"] or (env_vals.get("GOOGLE_SERVICE_ACCOUNT_JSON") or "").strip()
            cfg["sa_path"] = cfg["sa_path"] or (env_vals.get("GOOGLE_SERVICE_ACCOUNT_PATH") or "").strip()
        cfg["folder_id"] = cfg["folder_id"] or DEFAULT_DRIVE_FOLDER_ID
        has_creds = bool(cfg["sa_json"] or (cfg["sa_path"] and os.path.isfile(cfg["sa_path"])))
        self._drive_cfg_cache = (now, cfg, bool(cfg["folder_id"] and has_creds))
        return cfg

    def is_drive_configured(self) -> bool:
        now = time.monotonic()
        cached = self._drive_cfg_cache
        if cached is not None and (now - cached[0]) < 30.0:
            return cached[2]
        self._resolve_drive_config()
        return bool(self._drive_cfg_cache and self._drive_cfg_cache[2])

    def _load_drive_creds(self):
        with self._token_lock:
            if self._drive_creds is not None:
                return self._drive_creds
            cfg = self._resolve_drive_config()
            if cfg["sa_json"]:
                creds = service_account.Credentials.from_service_account_info(
                    _parse_service_account_json(cfg["sa_json"]),
                    scopes=DRIVE_READONLY_SCOPE,
                )
            elif cfg["sa_path"] and os.path.isfile(cfg["sa_path"]):
                creds = service_account.Credentials.from_service_account_file(
                    cfg["sa_path"],
                    scopes=DRIVE_READONLY_SCOPE,
                )
            else:
                return None
            self._drive_creds = creds
            return creds

    def _get_drive_bearer_token(self, force_refresh: bool = False) -> Optional[str]:
        with self._token_lock:
            creds = self._drive_creds
            if creds is None:
                cfg = self._resolve_drive_config()
                if cfg["sa_json"]:
                    creds = service_account.Credentials.from_service_account_info(
                        _parse_service_account_json(cfg["sa_json"]),
                        scopes=DRIVE_READONLY_SCOPE,
                    )
                elif cfg["sa_path"] and os.path.isfile(cfg["sa_path"]):
                    creds = service_account.Credentials.from_service_account_file(
                        cfg["sa_path"],
                        scopes=DRIVE_READONLY_SCOPE,
                    )
                else:
                    return None
                self._drive_creds = creds
            if force_refresh or not creds.valid or not creds.token:
                creds.refresh(GoogleAuthRequest(session=self._http_session))
            return creds.token

    def _drive_list_files_rest(
        self,
        *,
        folder_id: str,
        page_token: Optional[str] = None,
        timeout: float = 25.0,
    ) -> Dict[str, Any]:
        """Lista archivos de Google Drive v3 en SOLO LECTURA vía `requests` (compatible con proxies HTTP/HTTPS)."""
        token = self._get_drive_bearer_token()
        if not token:
            return {}
        params: Dict[str, str] = {
            "q": f"'{folder_id}' in parents and trashed = false",
            "fields": "nextPageToken, files(id, name, mimeType, size, thumbnailLink, imageMediaMetadata(width,height))",
            "pageSize": "1000",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if page_token:
            params["pageToken"] = page_token
        url = "https://www.googleapis.com/drive/v3/files"
        if not is_trusted_google_drive_url(url):
            return {}
        resp = self._http_session.get(
            url,
            headers={"Authorization": f"Bearer {token}"},
            params=params,
            timeout=timeout,
            stream=True,
        )
        try:
            if resp.status_code == 401:
                resp.close()
                token = self._get_drive_bearer_token(force_refresh=True)
                if not token:
                    return {}
                resp = self._http_session.get(
                    url,
                    headers={"Authorization": f"Bearer {token}"},
                    params=params,
                    timeout=timeout,
                    stream=True,
                )
            resp.raise_for_status()
            body = _read_response_bounded(resp, max_bytes=MAX_DOWNLOAD_BYTES)
            if not body:
                return {}
            return json.loads(body.decode("utf-8"))
        finally:
            close_fn = getattr(resp, "close", None)
            if callable(close_fn):
                close_fn()

    def _index_drive_entries(
        self,
        entries: List[DrivePhotoEntry],
        *,
        scan_iso: Optional[str] = None,
        scan_ts: Optional[float] = None,
    ) -> None:
        """Reconstruye de forma atómica los índices en RAM de Google Drive (productos y muestrarios)."""
        by_file_id: Dict[str, DrivePhotoEntry] = {}
        sku_map: Dict[str, List[DrivePhotoEntry]] = defaultdict(list)
        compact_map: Dict[str, List[DrivePhotoEntry]] = defaultdict(list)
        name_map: Dict[str, List[DrivePhotoEntry]] = defaultdict(list)
        nodims_map: Dict[str, List[DrivePhotoEntry]] = defaultdict(list)
        anchor_words: Dict[str, List[Tuple[FrozenSet[str], int, DrivePhotoEntry]]] = defaultdict(list)
        prefix8_map: Dict[str, List[Tuple[str, DrivePhotoEntry]]] = defaultdict(list)
        swatch_exact: Dict[str, Dict[str, List[DrivePhotoEntry]]] = {
            tag: defaultdict(list) for tag in SWATCH_FOLDER_TAGS
        }
        swatch_clean: Dict[str, Dict[str, List[DrivePhotoEntry]]] = {
            tag: defaultdict(list) for tag in SWATCH_FOLDER_TAGS
        }

        for entry in entries:
            by_file_id[entry.file_id] = entry
            stem = entry.stem
            stem_up = stem.strip().upper()
            if entry.folder_tag in SWATCH_FOLDER_TAGS:
                ex_keys, cl_keys = _extract_swatch_index_keys(stem, entry.folder_tag)
                for ek in ex_keys:
                    swatch_exact[entry.folder_tag][ek].append(entry)
                for ck in cl_keys:
                    swatch_clean[entry.folder_tag][ck].append(entry)

            if len(stem_up) >= 8:
                prefix8_map[stem_up[:8]].append((stem_up, entry))
            for k in _extract_local_sku_keys(stem):
                sku_map[k].append(entry)
                ck = re.sub(r"[^A-Z0-9]", "", k)
                if ck:
                    compact_map[ck].append(entry)
            norm_name, nodims_keys, word_set = _extract_stem_name_forms(stem)
            if norm_name:
                name_map[norm_name].append(entry)
            for nd in nodims_keys:
                nodims_map[nd].append(entry)
            if len(word_set) >= 3 and entry.folder_tag not in SWATCH_FOLDER_TAGS:
                anchor = max(word_set, key=len)
                anchor_words[anchor].append((word_set, len(word_set), entry))

        now_ts = scan_ts if scan_ts is not None else time.time()
        now_iso_str = scan_iso or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_ts))
        with self._lock:
            self._drive_by_file_id = by_file_id
            self._drive_sku_map = dict(sku_map)
            self._drive_compact_map = dict(compact_map)
            self._drive_name_map = dict(name_map)
            self._drive_nodims_map = dict(nodims_map)
            self._drive_anchor_words = dict(anchor_words)
            self._drive_prefix8_map = dict(prefix8_map)
            self._drive_swatch_map = {tag: dict(mp) for tag, mp in swatch_exact.items()}
            self._drive_swatch_clean_map = {tag: dict(mp) for tag, mp in swatch_clean.items()}
            self._drive_total_files = len(by_file_id)
            self._drive_last_scan_ts = now_ts
            self._drive_last_scan_iso = now_iso_str
            self._drive_last_error = None
            self._drive_lookup_cache.clear()

    def sync_drive_index(self, *, force: bool = False) -> Dict[str, Any]:
        """Indexa recursivamente en RAM `COTIZACION_DRIVE_FOLDER_ID` con scope `drive.readonly`."""
        cfg = self._resolve_drive_config()
        folder_id = cfg["folder_id"]
        if not folder_id or not self.is_drive_configured():
            with self._lock:
                self._drive_last_error = None
            return self.get_status()

        wait_event: Optional[threading.Event] = None
        with self._lock:
            if self._drive_scanning:
                wait_event = self._drive_scan_done_event
            elif not force and self._drive_total_files > 0 and (time.time() - self._drive_last_scan_ts) < DRIVE_SCAN_TTL_SECONDS:
                return self.get_status()
            else:
                self._drive_scanning = True
                self._drive_folders_done = 0
                self._drive_scan_done_event.clear()

        if wait_event is not None:
            wait_event.wait(timeout=90.0)
            return self.get_status()

        try:
            if not self._get_drive_bearer_token():
                return self.get_status()

            collected: List[DrivePhotoEntry] = []
            queue: List[Tuple[str, str]] = [(folder_id, "")]
            visited: Set[str] = set()

            while queue:
                current_folder, current_tag = queue.pop(0)
                if current_folder in visited:
                    continue
                visited.add(current_folder)

                page_token = None
                while True:
                    res = self._drive_list_files_rest(
                        folder_id=current_folder,
                        page_token=page_token,
                        timeout=25.0,
                    )
                    for f in res.get("files", []):
                        mime = f.get("mimeType", "")
                        fname = f.get("name", "")
                        if mime == "application/vnd.google-apps.folder":
                            child_tag = classify_drive_folder_tag(fname, current_tag)
                            queue.append((str(f["id"]), child_tag))
                            continue
                        dot = fname.rfind(".")
                        if dot <= 0 or fname[dot:].lower() not in IMAGE_EXTENSIONS:
                            continue
                        stem = fname[:dot]
                        meta = f.get("imageMediaMetadata") or {}
                        raw_thumb = f.get("thumbnailLink") or ""
                        thumb_url = re.sub(r"=s\d+$", "=s360", raw_thumb) if raw_thumb else ""
                        if current_tag in SWATCH_FOLDER_TAGS:
                            is_finish = True
                        elif current_tag == "portada":
                            is_finish = False
                        else:
                            is_finish = _is_finish_stem(stem)
                        collected.append(
                            DrivePhotoEntry(
                                file_id=str(f["id"]),
                                stem=stem,
                                file_size=int(f.get("size") or 0),
                                width=int(meta.get("width") or 0),
                                height=int(meta.get("height") or 0),
                                thumbnail_url=thumb_url,
                                is_finish=is_finish,
                                folder_tag=current_tag,
                            )
                        )

                    page_token = res.get("nextPageToken")
                    if not page_token:
                        break

                with self._lock:
                    self._drive_folders_done += 1

            now = time.time()
            now_str = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
            self._index_drive_entries(collected, scan_iso=now_str, scan_ts=now)
        except Exception as exc:
            with self._lock:
                self._drive_last_error = f"{type(exc).__name__}: {str(exc)[:140]}"
        finally:
            with self._lock:
                self._drive_scanning = False
                self._drive_scan_done_event.set()

        return self.get_status()

    def start_drive_background_scan(self, *, only_when_no_local: bool = False) -> None:
        """Lanza la indexación en RAM de Google Drive (`drive.readonly`) en un hilo no bloqueante."""
        if only_when_no_local and _safe_dir_exists(self.local_fallback_dir):
            return
        if not self.is_drive_configured():
            return
        with self._lock:
            if self._drive_scanning or self._drive_total_files > 0:
                return
        t = threading.Thread(target=self.sync_drive_index, name="drive-photo-indexer", daemon=True)
        t.start()

    def _pick_best_drive(self, candidates: List[DrivePhotoEntry], *, prefer_finish: bool = False) -> Optional[DrivePhotoEntry]:
        if not candidates:
            return None
        filtered = [c for c in candidates if c.is_finish == prefer_finish]
        if filtered:
            pool = filtered
        elif prefer_finish:
            return None
        else:
            pool = [c for c in candidates if c.folder_tag not in SWATCH_FOLDER_TAGS]
        if not pool:
            return None
        non_archived = [c for c in pool if c.folder_tag != "archivada"]
        if non_archived:
            pool = non_archived
        return max(
            pool,
            key=lambda c: (
                1 if (not prefer_finish and c.folder_tag in ("producto", "")) else 0,
                c.width * c.height,
                c.file_size,
            ),
        )

    def _lookup_drive_entry(
        self,
        sku: str,
        product_name: str = "",
    ) -> Tuple[Optional[DrivePhotoEntry], Optional[DrivePhotoEntry]]:
        with self._lock:
            if not self._drive_total_files:
                return None, None
            clave_up = (sku or "").strip().upper()
            norm_name = _normalize_text(product_name) if product_name else ""
            ckey = (clave_up, norm_name)
            if ckey in self._drive_lookup_cache:
                return self._drive_lookup_cache[ckey]

            candidates: List[DrivePhotoEntry] = list(self._drive_sku_map.get(clave_up, []))
            if not candidates and clave_up and (clave_up.startswith("INV-") or clave_up.startswith("INV_")):
                candidates = list(self._drive_sku_map.get(clave_up[4:].strip(), []))
            if not candidates and clave_up:
                comp = re.sub(r"[^A-Z0-9]", "", clave_up)
                candidates = list(self._drive_compact_map.get(comp, []))
                if not candidates and comp.startswith("INV") and len(comp) > 3:
                    candidates = list(self._drive_compact_map.get(comp[3:], []))
            if not candidates and len(clave_up) >= 8:
                bucket = self._drive_prefix8_map.get(clave_up[:8])
                if bucket:
                    candidates = [ent for st, ent in bucket if st.startswith(clave_up)]
            if not candidates and clave_up:
                comp = re.sub(r"[^A-Z0-9]", "", clave_up)
                if len(comp) >= 8:
                    bucket = self._drive_prefix8_map.get(comp[:8])
                    if bucket:
                        candidates = [ent for st, ent in bucket if re.sub(r"[^A-Z0-9]", "", st).startswith(comp)]
            if not candidates and norm_name:
                candidates = list(self._drive_name_map.get(norm_name, []))
                if not candidates:
                    nd_name = _strip_dims(norm_name)
                    if nd_name:
                        candidates = list(self._drive_nodims_map.get(nd_name, []))
                        if not candidates:
                            nm_words = frozenset(w for w in nd_name.split() if len(w) >= 2)
                            if len(nm_words) >= 3:
                                best_len = 0
                                best_assets: List[DrivePhotoEntry] = []
                                for word in nm_words:
                                    for st_words, st_len, ent in self._drive_anchor_words.get(word, ()):
                                        if st_len < best_len:
                                            continue
                                        if st_words.issubset(nm_words):
                                            if st_len > best_len:
                                                best_len = st_len
                                                best_assets = [ent]
                                            else:
                                                best_assets.append(ent)
                                candidates = best_assets

            best_prod = self._pick_best_drive(candidates, prefer_finish=False)
            best_fin = self._pick_best_drive(candidates, prefer_finish=True)
            pair = (best_prod, best_fin)
            self._drive_lookup_cache[ckey] = pair
            return pair

    def _fetch_drive_url_bounded(
        self,
        url: str,
        *,
        token: Optional[str],
        params: Optional[Dict[str, str]] = None,
        timeout: Tuple[float, float] = (6, 12),
        max_bytes: int = MAX_DOWNLOAD_BYTES,
    ) -> Tuple[int, Optional[bytes], str]:
        """Descarga en RAM validando host Google (`*.googleapis.com`, `*.googleusercontent.com`, `*.google.com`)
        antes de adjuntar `Authorization: Bearer` (incluyendo redirecciones) y acotando a `max_bytes`.
        """
        current_url = str(url or "").strip()
        current_params = params
        for _ in range(4):
            if not is_trusted_google_drive_url(current_url):
                return 0, None, ""
            headers: Dict[str, str] = {}
            if token and is_trusted_google_drive_url(current_url):
                headers["Authorization"] = f"Bearer {token}"
            req_kwargs: Dict[str, Any] = {
                "headers": headers,
                "timeout": timeout,
                "stream": True,
                "allow_redirects": False,
            }
            if current_params is not None:
                req_kwargs["params"] = current_params
            try:
                resp = self._http_session.get(current_url, **req_kwargs)
            except TypeError:
                req_kwargs.pop("stream", None)
                req_kwargs.pop("allow_redirects", None)
                resp = self._http_session.get(current_url, **req_kwargs)

            try:
                status = int(getattr(resp, "status_code", 0) or 0)
                rheaders = getattr(resp, "headers", None) or {}
                if status in (301, 302, 303, 307, 308):
                    loc = rheaders.get("Location") or rheaders.get("location")
                    if not loc:
                        return status, None, ""
                    next_url = urljoin(current_url, str(loc).strip())
                    if not is_trusted_google_drive_url(next_url):
                        return 0, None, ""
                    current_url = next_url
                    current_params = None
                    continue
                ctype = str(rheaders.get("Content-Type") or rheaders.get("content-type") or "").split(";")[0].strip().lower()
                if status != 200:
                    return status, None, ctype
                data = _read_response_bounded(resp, max_bytes=max_bytes)
                return status, data, ctype
            finally:
                close_fn = getattr(resp, "close", None)
                if callable(close_fn):
                    close_fn()
        return 0, None, ""

    def get_drive_thumbnail_bytes(
        self,
        file_id: str,
        *,
        max_size: Tuple[int, int] = THUMBNAIL_MAX_SIZE,
    ) -> Optional[Tuple[bytes, str]]:
        """Obtiene y cachea en RAM una miniatura WebP/JPEG desde Google Drive (`drive.readonly`).

        Valida estrictamente `file_id`, verifica host Google antes de adjuntar `Authorization: Bearer`,
        limita la descarga a `MAX_DOWNLOAD_BYTES` y nunca escribe archivos temporales en disco.
        """
        fid = (file_id or "").strip()
        if not DRIVE_FILE_ID_RE.match(fid):
            return None

        cache_key = (fid, int(max_size[0]), int(max_size[1]))
        with self._lock:
            cached = self._drive_thumb_cache.get(cache_key)
            if cached is not None:
                self._drive_thumb_cache.move_to_end(cache_key)
                return cached
            entry = self._drive_by_file_id.get(fid)

        result: Optional[Tuple[bytes, str]] = None

        # Ruta rápida: usar thumbnailLink de Drive (solo si apunta a un host Google de confianza)
        if entry and entry.thumbnail_url and max_size == THUMBNAIL_MAX_SIZE and is_trusted_google_drive_url(entry.thumbnail_url):
            for attempt in range(2):
                token = self._get_drive_bearer_token(force_refresh=(attempt == 1))
                if not token:
                    break
                try:
                    status, thumb_bytes, ctype = self._fetch_drive_url_bounded(
                        entry.thumbnail_url,
                        token=token,
                        timeout=(6, 12),
                        max_bytes=MAX_DOWNLOAD_BYTES,
                    )
                    if status == 200 and thumb_bytes and ctype.startswith("image/"):
                        result = (thumb_bytes, ctype)
                        break
                    if status != 401:
                        break
                except requests.RequestException:
                    continue

        # Fallback: descarga de solo lectura `alt=media` + Pillow WebP/JPEG en RAM
        if result is None:
            url = f"https://www.googleapis.com/drive/v3/files/{fid}"
            params = {"alt": "media", "supportsAllDrives": "true"}
            raw_bytes: Optional[bytes] = None
            for attempt in range(2):
                token = self._get_drive_bearer_token(force_refresh=(attempt == 1))
                if not token:
                    break
                try:
                    status, body_bytes, _ = self._fetch_drive_url_bounded(
                        url,
                        token=token,
                        params=params,
                        timeout=(8, 25),
                        max_bytes=MAX_DOWNLOAD_BYTES,
                    )
                    if status == 200 and body_bytes:
                        raw_bytes = body_bytes
                        break
                    if status not in (401, 500, 502, 503, 504):
                        break
                except requests.RequestException:
                    continue
            if raw_bytes:
                result = _encode_thumbnail_in_ram(raw_bytes, max_size)

        if result is not None:
            with self._lock:
                self._drive_thumb_cache[cache_key] = result
                self._drive_thumb_cache.move_to_end(cache_key)
                while len(self._drive_thumb_cache) > THUMBNAIL_CACHE_MAX:
                    self._drive_thumb_cache.popitem(last=False)
        return result

    # ------------------------------------------------------------------
    # Estado y resolución combinada (1 Google Drive Cotizacipón -> 2 Local fallback si no hay creds Google)
    # ------------------------------------------------------------------

    def get_status(self, *, not_modified: Optional[bool] = None) -> Dict[str, Any]:
        local_avail = _safe_dir_exists(self.local_fallback_dir)
        drive_cfg = self.is_drive_configured()
        drive_folder_id = self._resolve_drive_config()["folder_id"]
        with self._lock:
            drive_finish_count = sum(1 for e in self._drive_by_file_id.values() if e.is_finish)
            swatches_by_folder: Dict[str, int] = {
                "tela": 0,
                "madera": 0,
                "material": 0,
                "tela_madera": 0,
            }
            folder_breakdown: Dict[str, int] = defaultdict(int)
            for e in self._drive_by_file_id.values():
                if e.folder_tag:
                    folder_breakdown[e.folder_tag] += 1
                if e.folder_tag in swatches_by_folder:
                    swatches_by_folder[e.folder_tag] += 1
            gh_tree_finish_keys = sum(1 for v in self._by_key.values() if "finish" in v)
            mcp_finish_keys = len(set(self._mcp_finish_url_by_sku.keys()) | set(self._mcp_finish_drive_by_sku.keys()))
            total_finish_keys = drive_finish_count + gh_tree_finish_keys + mcp_finish_keys
            drive_info = {
                "enabled": True,
                "disabled": False,
                "configured": drive_cfg,
                "folder_id": drive_folder_id,
                "primary": True,
                "mode": "solo_lectura_drive_ram",
                "scope": DRIVE_READONLY_SCOPE[0],
                "indexed_files": self._drive_total_files,
                "indexed_skus": len(self._drive_sku_map),
                "finish_files": drive_finish_count,
                "swatches_by_folder": dict(swatches_by_folder),
                "folders_breakdown": dict(folder_breakdown),
                "folders_done": self._drive_folders_done,
                "last_scan_at": self._drive_last_scan_iso,
                "scanning": self._drive_scanning,
                "last_error": self._drive_last_error,
                "status": (
                    "conectado"
                    if self._drive_total_files > 0
                    else ("escaneando" if self._drive_scanning else ("listo" if drive_cfg else "sin_credenciales"))
                ),
            }
            has_drive_data = drive_cfg or self._drive_total_files > 0
            primary_source = "google_drive" if has_drive_data else ("local_cotizacion" if local_avail else "github")
            status: Dict[str, Any] = {
                "enabled": True,
                "disabled": False,
                "primary_source": primary_source,
                "drive_folder_id": drive_folder_id,
                "repo": f"{self.owner}/{self.repo}",
                "branch": self.branch,
                "folder": GITHUB_FOLDER_PREFIX,
                "mode": "solo_lectura_drive_ram" if has_drive_data else "solo_lectura_local_ram",
                "local_fallback_mode": "solo_lectura_ram",
                "etag": self._etag,
                "last_sync_at": self._drive_last_scan_iso or self._last_sync_iso or self._local_last_scan_iso,
                "ttl_seconds": DRIVE_SCAN_TTL_SECONDS,
                "indexed_files": self._drive_total_files if has_drive_data else (self._local_total_files or self._total_files),
                "indexed_keys": len(self._drive_sku_map) if has_drive_data else (len(self._local_sku_map) or len(self._by_key)),
                "keys_with_finish": total_finish_keys if has_drive_data else (gh_tree_finish_keys + mcp_finish_keys),
                "swatches_by_folder": dict(swatches_by_folder),
                "drive_folders_breakdown": dict(folder_breakdown),
                "github_indexed_files": self._total_files,
                "github_indexed_keys": len(self._by_key),
                "github_finish_keys": gh_tree_finish_keys + mcp_finish_keys,
                "github_last_sync_at": self._last_sync_iso or self._mcp_refs_last_sync_iso,
                "mcp_product_url_refs": len(self._mcp_product_url_by_sku),
                "mcp_finish_url_refs": len(self._mcp_finish_url_by_sku),
                "mcp_product_drive_refs": len(self._mcp_product_drive_by_sku),
                "mcp_finish_drive_refs": len(self._mcp_finish_drive_by_sku),
                "last_error": self._drive_last_error if drive_cfg else (self._local_last_error or self._last_error),
                "local_fallback_available": local_avail,
                "local_indexed_files": self._local_total_files,
                "local_indexed_skus": len(self._local_sku_map),
                "local_last_scan_at": self._local_last_scan_iso,
                "local_scanning": self._local_scanning,
                "local_last_error": self._local_last_error,
                "drive_configured": drive_cfg,
                "drive_indexed_files": self._drive_total_files,
                "drive_indexed_skus": len(self._drive_sku_map),
                "drive_finish_files": drive_finish_count,
                "drive_last_scan_at": self._drive_last_scan_iso,
                "drive_scanning": self._drive_scanning,
                "drive_last_error": self._drive_last_error,
                "drive_photos": drive_info,
            }
            if not_modified is not None:
                status["not_modified"] = not_modified
            return status

    def list_keys(self) -> List[str]:
        self.ensure_fresh()
        with self._lock:
            return sorted(self._by_key.keys())

    def _lookup_github_entry(self, *candidates: Optional[str]) -> Tuple[Optional[str], Optional[Dict[str, Tuple[int, str]]]]:
        with self._lock:
            for cand in candidates:
                if not cand:
                    continue
                norm = normalize_photo_key(cand)
                if norm in self._by_key:
                    return norm, self._by_key[norm]
                comp = norm.replace("-", "")
                if comp in self._by_compact:
                    matched = self._by_compact[comp]
                    return matched, self._by_key[matched]
        return None, None

    def _lookup_mcp_ref_sku(self, *candidates: Optional[str]) -> Optional[str]:
        with self._lock:
            for cand in candidates:
                if not cand:
                    continue
                up = str(cand).strip().upper()
                if not up:
                    continue
                if (
                    up in self._mcp_product_url_by_sku
                    or up in self._mcp_finish_url_by_sku
                    or up in self._mcp_product_drive_by_sku
                    or up in self._mcp_finish_drive_by_sku
                ):
                    return up
                comp = re.sub(r"[^A-Z0-9]", "", up)
                if comp and comp in self._mcp_compact_to_sku:
                    return self._mcp_compact_to_sku[comp]
        return None

    def get_photos_for_product(
        self,
        sku: str,
        *,
        photo_key: Optional[str] = None,
        supplier_sku: Optional[str] = None,
        product_name: str = "",
        supplier_name: str = "",
        auto_sync: bool = True,
    ) -> Dict[str, Any]:
        """Devuelve URLs de fotos de producto y 2ª foto de tela/acabado (0 copias en disco):
        - Foto de producto: 1) Google Drive `Cotizacipón` -> 2) `MCP-REPOCITORIO` -> 3) fallback local (sin creds Google).
        - 2ª foto (tela/acabado): 1) Google Drive `Cotizacipón` -> 2) `MCP-REPOCITORIO` (`-finish` / `creata-finishes.js`) -> 3) fallback local.
        """
        if auto_sync:
            self.ensure_fresh()

        matched_key: Optional[str] = None
        product_url: Optional[str] = None
        finish_url: Optional[str] = None
        product_source = "none"
        finish_source = "none"
        gallery: List[Dict[str, str]] = []
        seen_gallery_urls: Set[str] = set()
        source = "none"
        drive_cfg = self.is_drive_configured()

        def _append_gallery(kind: str, url: str, path: str) -> None:
            if url and url not in seen_gallery_urls:
                seen_gallery_urls.add(url)
                gallery.append({"kind": kind, "url": url, "path": path})

        cand_skus: List[str] = []
        for raw_c in (sku, photo_key, supplier_sku):
            cs = (raw_c or "").strip()
            if cs and cs not in cand_skus:
                cand_skus.append(cs)
        if not cand_skus and product_name:
            cand_skus = [""]

        # ------------------------------------------------------------------
        # Prioridad 1 (PRINCIPAL): Google Drive `Cotizacipón` (`1OZIssxbDxu001aO_iLeyvWHaHnWlqDmg`, drive.readonly)
        # ------------------------------------------------------------------
        if self._drive_total_files > 0:
            for idx_c, cand_sku in enumerate(cand_skus):
                drive_prod, drive_fin = self._lookup_drive_entry(
                    cand_sku, product_name=(product_name if idx_c == 0 else "")
                )
                if drive_prod or drive_fin:
                    if drive_prod and not product_url:
                        source = "google_drive"
                        product_source = "google_drive"
                        matched_key = drive_prod.stem
                        product_url = self.build_drive_api_url(drive_prod.file_id)
                        _append_gallery("drive_product", product_url, drive_prod.file_id)
                    if drive_fin and not finish_url:
                        if source == "none":
                            source = "google_drive"
                            matched_key = drive_fin.stem
                        finish_source = "google_drive"
                        finish_url = self.build_drive_api_url(drive_fin.file_id)
                        _append_gallery("drive_finish", finish_url, drive_fin.file_id)
                    if product_url and finish_url:
                        break

        # ------------------------------------------------------------------
        # Prioridad 2 (COMPLEMENTO POR SLOT INDEPENDIENTE): `ikerreyna3942-debug/MCP-REPOCITORIO` (0 copias)
        #   2a) Árbol `fotos/` (`-hero`, `-ambiente`, `-view1..4`, `-finish`) -> URL directa `raw.githubusercontent.com`
        #   2b) `admin-data` / `creata-finishes.js` / `admin-sku-db` / `inventario-data` en RAM
        # ------------------------------------------------------------------
        if (not product_url or not finish_url) and self._by_key:
            gh_key, kind_map = self._lookup_github_entry(photo_key, sku, supplier_sku)
            if kind_map:
                if not product_url:
                    for kind in PRODUCT_KIND_PRIORITY:
                        if kind in kind_map:
                            product_url = self.build_raw_url(kind_map[kind][1])
                            product_source = "mcp_repositorio"
                            if source == "none":
                                source = "github"
                                matched_key = gh_key
                            break
                if not finish_url:
                    for kind in FINISH_KIND_PRIORITY:
                        if kind in kind_map:
                            finish_url = self.build_raw_url(kind_map[kind][1])
                            finish_source = "mcp_repositorio"
                            if source == "none":
                                source = "github"
                                matched_key = gh_key
                            break
                for kind in ("hero", "ambiente", "finish", "view1", "view2", "view3", "view4"):
                    if kind in kind_map:
                        _append_gallery(kind, self.build_raw_url(kind_map[kind][1]), kind_map[kind][1])

        if (not product_url or not finish_url) and (
            self._mcp_product_url_by_sku
            or self._mcp_finish_url_by_sku
            or self._mcp_product_drive_by_sku
            or self._mcp_finish_drive_by_sku
        ):
            mcp_sku = self._lookup_mcp_ref_sku(sku, photo_key, supplier_sku)
            if mcp_sku:
                with self._lock:
                    m_prod_url = self._mcp_product_url_by_sku.get(mcp_sku)
                    m_fin_url = self._mcp_finish_url_by_sku.get(mcp_sku)
                    m_prod_fid = self._mcp_product_drive_by_sku.get(mcp_sku)
                    m_fin_fid = self._mcp_finish_drive_by_sku.get(mcp_sku)
                    m_gallery = list(self._mcp_gallery_by_sku.get(mcp_sku, ()))

                if not product_url:
                    if m_prod_url:
                        product_url = m_prod_url
                        product_source = "mcp_repositorio"
                        if source == "none":
                            source = "github"
                            matched_key = mcp_sku
                        _append_gallery("mcp_product", product_url, m_prod_url)
                    elif m_prod_fid and drive_cfg:
                        product_url = self.build_drive_api_url(m_prod_fid)
                        product_source = "mcp_repositorio_drive"
                        if source == "none":
                            source = "google_drive"
                            matched_key = mcp_sku
                        _append_gallery("mcp_drive_product", product_url, m_prod_fid)

                if not finish_url:
                    if m_fin_url:
                        finish_url = m_fin_url
                        finish_source = "mcp_repositorio"
                        if source == "none":
                            source = "github"
                            matched_key = mcp_sku
                        _append_gallery("mcp_finish", finish_url, m_fin_url)
                    elif m_fin_fid and drive_cfg:
                        finish_url = self.build_drive_api_url(m_fin_fid)
                        finish_source = "mcp_repositorio_drive"
                        if source == "none":
                            source = "google_drive"
                            matched_key = mcp_sku
                        _append_gallery("mcp_drive_finish", finish_url, m_fin_fid)

                for gu in m_gallery:
                    _append_gallery("mcp_gallery", gu, gu)

        # ------------------------------------------------------------------
        # Prioridad 3 (FALLBACK SOLO SIN CREDENCIALES GOOGLE): Carpeta local `Cotizacipón` en RAM
        # ------------------------------------------------------------------
        if (not product_url or not finish_url) and self._local_total_files > 0 and not drive_cfg:
            for idx_c, cand_sku in enumerate(cand_skus):
                local_prod, local_fin = self._lookup_local_entry(
                    cand_sku, product_name=(product_name if idx_c == 0 else "")
                )
                if local_prod or local_fin:
                    if local_prod and not product_url:
                        source = "local_cotizacion"
                        product_source = "local_cotizacion"
                        matched_key = local_prod.stem
                        product_url = self.build_local_api_url(local_prod.rel_path)
                        _append_gallery("local_product", product_url, local_prod.rel_path)
                    if local_fin and not finish_url:
                        if source == "none":
                            source = "local_cotizacion"
                            matched_key = local_fin.stem
                        finish_source = "local_cotizacion"
                        finish_url = self.build_local_api_url(local_fin.rel_path)
                        _append_gallery("local_finish", finish_url, local_fin.rel_path)
                    if product_url and finish_url:
                        break

        # ------------------------------------------------------------------
        # Prioridad 2.5 (MUESTRARIO DRIVE POR NOMBRE DEL PRODUCTO):
        #   Si el producto aún no tiene 2ª foto, busca coincidencia contigua exacta
        #   en `3. TELA - MADERA` -> `4. TELAS` -> `5. MADERAS` -> `6. MATERIALES`
        #   (ej. "BASE ATENAS MAT ATENEA SNOW TACUBA" -> `ATENEA SNOW- TACUBA.jpg`).
        # ------------------------------------------------------------------
        if not finish_url and product_name and (self._drive_swatch_map or self._drive_swatch_clean_map):
            sw_match = self.lookup_finish_swatch_from_product_name(
                product_name, supplier_name=supplier_name
            )
            if sw_match:
                sw_tag, sw_url = sw_match
                finish_url = sw_url
                finish_source = f"google_drive_{sw_tag}"
                if source == "none":
                    source = "google_drive"
                    matched_key = product_name
                _append_gallery(f"drive_{sw_tag}", sw_url, sw_tag)

        return {
            "matched_key": matched_key,
            "source": source,
            "product_source": product_source,
            "finish_source": finish_source,
            "product_photo_url": product_url,
            "finish_photo_url": finish_url,
            "has_product_photo": bool(product_url),
            "has_finish_photo": bool(finish_url),
            "gallery": gallery,
        }

    # ------------------------------------------------------------------
    # Streaming SOLO LECTURA local + miniaturas en RAM (sin archivos en disco)
    # ------------------------------------------------------------------

    def resolve_local_readonly_path(self, rel_path: str) -> Optional[Path]:
        """Resuelve una ruta relativa dentro de la carpeta local autorizada (solo lectura).

        Bloquea cualquier intento de path traversal fuera de `local_fallback_dir`.
        """
        if not _safe_dir_exists(self.local_fallback_dir):
            return None
        decoded = unquote(rel_path or "").replace("\\", "/").lstrip("/")
        if not decoded or ".." in decoded.split("/"):
            return None
        root = self.local_fallback_dir.resolve()  # type: ignore[union-attr]
        candidate = (root / decoded).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            return None
        if not _safe_file_exists(candidate):
            return None
        if candidate.suffix.lower() not in IMAGE_EXTENSIONS:
            return None
        return candidate

    def get_local_thumbnail_bytes(
        self,
        rel_path: str,
        *,
        max_size: Tuple[int, int] = THUMBNAIL_MAX_SIZE,
    ) -> Optional[Tuple[bytes, str]]:
        """Genera y cachea en RAM una miniatura WebP/JPEG desde `Cotizacipón` (cero archivos en disco)."""
        resolved = self.resolve_local_readonly_path(rel_path)
        if resolved is None:
            return None
        cache_key = (str(resolved), int(max_size[0]), int(max_size[1]))
        with self._lock:
            cached = self._thumb_cache.get(cache_key)
            if cached is not None:
                self._thumb_cache.move_to_end(cache_key)
                return cached

        try:
            if resolved.stat().st_size > MAX_DOWNLOAD_BYTES:
                return None
            with resolved.open("rb") as fh:
                raw = fh.read(MAX_DOWNLOAD_BYTES + 1)
            if len(raw) > MAX_DOWNLOAD_BYTES:
                return None
        except OSError:
            return None

        result = _encode_thumbnail_in_ram(raw, max_size)
        if result is None:
            return None

        with self._lock:
            self._thumb_cache[cache_key] = result
            self._thumb_cache.move_to_end(cache_key)
            while len(self._thumb_cache) > THUMBNAIL_CACHE_MAX:
                self._thumb_cache.popitem(last=False)
        return result

    # ------------------------------------------------------------------
    # Búsqueda de muestrarios (`4. TELAS`, `5. MADERAS`, `6. MATERIALES`, `3. TELA - MADERA`)
    # ------------------------------------------------------------------

    @staticmethod
    def _pick_best_swatch(entries: List[DrivePhotoEntry], supplier_norm: str = "") -> Optional[DrivePhotoEntry]:
        if not entries:
            return None
        if supplier_norm:
            sup_words = [w for w in supplier_norm.split() if len(w) >= 3]
            if sup_words:
                sup_hits = [
                    e for e in entries
                    if any(w in _normalize_text(e.stem).split() for w in sup_words)
                ]
                if sup_hits:
                    entries = sup_hits
        return max(entries, key=lambda c: (c.width * c.height, c.file_size))

    _GENERIC_SINGLE_WORD_SWATCH_STOP: FrozenSet[str] = frozenset(
        {
            "BLANCO", "BLANCA", "NEGRO", "NEGRA", "GRIS", "BEIGE", "ARENA",
            "CAFE", "MARRON", "AZUL", "VERDE", "ROJO", "ROJA", "ROSA",
            "ORO", "PLATA", "COBRE", "CRISTAL", "VIDRIO", "METAL", "TELA",
            "LINO", "MADERA", "PIEL", "CUERO", "ACABADO", "MATERIAL",
            "TEXTURA", "CUBIERTA", "MESA", "SILLA", "SILLON", "SOFA",
            "BASE", "CAMA", "BURO", "ESPEJO", "LAMPARA", "BANCO", "BANCA",
            "COMEDOR", "SALA", "RECAMARA", "GENERAL", "COPIA", "NATURAL",
            "CLARO", "CLARA", "OSCURO", "OSCURA", "MEDIO", "PEQUENO",
            "GRANDE", "REDONDO", "CUADRADO", "OVALADO", "ALTO", "BAJO",
            "CREMA", "CREAM", "IVORY", "SNOW", "PEARL", "SAND", "LINEN",
        }
    )

    def lookup_finish_swatch_from_product_name(
        self,
        product_name: str,
        supplier_name: str = "",
    ) -> Optional[Tuple[str, str]]:
        """Busca en O(1) por n-gramas contiguos una muestra en Drive dentro de `product_name`.

        Prioridad de carpetas: `tela_madera` -> `tela` -> `madera` -> `material`.
        Evita falsos positivos ignorando palabras genéricas de 1 solo token (ej. `BLANCO`, `ORO`).
        Devuelve `(folder_tag, /api/photos/drive/<file_id>)` o `None`.
        """
        norm = _normalize_text(product_name)
        if not norm:
            return None
        words = norm.split()
        if not words:
            return None
        sup_norm = _normalize_text(supplier_name)

        with self._lock:
            if not self._drive_swatch_map and not self._drive_swatch_clean_map:
                return None

            # 1) N-gramas multi-palabra (5 -> 2 palabras) priorizando `tela_madera` -> `tela` -> `madera` -> `material`
            max_n = min(5, len(words))
            for folder_tag in ("tela_madera", "tela", "madera", "material"):
                ex_map = self._drive_swatch_map.get(folder_tag) or {}
                cl_map = self._drive_swatch_clean_map.get(folder_tag) or {}
                if not ex_map and not cl_map:
                    continue
                for n in range(max_n, 1, -1):
                    for i in range(len(words) - n + 1):
                        phrase = " ".join(words[i : i + n])
                        hits = ex_map.get(phrase) or cl_map.get(phrase)
                        if hits:
                            pick = self._pick_best_swatch(hits, sup_norm)
                            if pick:
                                return (folder_tag, self.build_drive_api_url(pick.file_id))

            # 2) Respaldo 1 token distintivo en `madera` o `tela` (ej. TACUBA, PAROTA, TZALAM, NOGAL, HABANO, BELLOTA)
            for folder_tag in ("madera", "tela"):
                ex_map = self._drive_swatch_map.get(folder_tag) or {}
                cl_map = self._drive_swatch_clean_map.get(folder_tag) or {}
                if not ex_map and not cl_map:
                    continue
                for w in words:
                    if len(w) < 5 or w in self._GENERIC_SINGLE_WORD_SWATCH_STOP or w.isdigit():
                        continue
                    if sup_norm and w in sup_norm.split():
                        continue
                    hits = ex_map.get(w) or cl_map.get(w)
                    if hits:
                        pick = self._pick_best_swatch(hits, sup_norm)
                        if pick:
                            return (folder_tag, self.build_drive_api_url(pick.file_id))

        return None

    def lookup_swatch_url(
        self,
        name: str,
        kind: str = "",
        secondary_name: str = "",
        supplier_name: str = "",
    ) -> Optional[str]:
        """Resuelve la URL solo lectura `/api/photos/drive/<file_id>` de una muestra de tela, madera, material o combinación.

        Orden de prioridad:
        1. Empate exacto en la carpeta `kind` (`tela`, `madera`, `material`, `tela_madera`).
        2. Empate limpio sin `- copia` ni sufijo de proveedor común en la carpeta `kind`.
        3. Empate exacto -> limpio en cualquier otra carpeta de muestrario.
        """
        raw_primary = SWATCH_COPY_STRIP_RE.sub("", str(name or "").strip()).strip()
        norm_primary = _normalize_text(raw_primary)
        if not norm_primary:
            return None

        raw_sec = SWATCH_COPY_STRIP_RE.sub("", str(secondary_name or "").strip()).strip()
        norm_sec = _normalize_text(raw_sec)
        sup_norm = _normalize_text(supplier_name)

        kind_raw = _normalize_text(kind).lower().replace(" ", "_")
        kind_aliases = {
            "tela": "tela",
            "telas": "tela",
            "madera": "madera",
            "maderas": "madera",
            "material": "material",
            "materiales": "material",
            "marmol": "material",
            "cubierta": "material",
            "tela_madera": "tela_madera",
        }
        norm_kind = kind_aliases.get(kind_raw, kind_raw)

        with self._lock:
            if not self._drive_swatch_map and not self._drive_swatch_clean_map:
                return None

            # Búsqueda combinada `3. TELA - MADERA`
            if norm_sec or norm_kind == "tela_madera":
                tm_exact = self._drive_swatch_map.get("tela_madera") or {}
                tm_clean = self._drive_swatch_clean_map.get("tela_madera") or {}
                if norm_sec:
                    p1_cl = re.sub(r"^(?:TELA|MADERA)\s+", "", _strip_swatch_supplier_suffix(norm_primary)).strip() or norm_primary
                    p2_cl = re.sub(r"^(?:TELA|MADERA)\s+", "", _strip_swatch_supplier_suffix(norm_sec)).strip() or norm_sec
                    exact_cands = [f"{norm_primary} {norm_sec}", f"{norm_sec} {norm_primary}"]
                    if sup_norm:
                        exact_cands = [
                            f"{norm_primary} {sup_norm} {norm_sec} {sup_norm}",
                            f"{norm_primary} {norm_sec} {sup_norm}",
                            *exact_cands,
                        ]
                    for ek in exact_cands:
                        hit = self._pick_best_swatch(tm_exact.get(ek) or [], sup_norm)
                        if hit:
                            return self.build_drive_api_url(hit.file_id)
                    for ck in (f"{p1_cl} {p2_cl}", f"{p2_cl} {p1_cl}", f"{norm_primary} {p2_cl}", f"{p1_cl} {norm_sec}"):
                        hit = self._pick_best_swatch(tm_clean.get(ck) or [], sup_norm)
                        if hit:
                            return self.build_drive_api_url(hit.file_id)
                else:
                    hit = self._pick_best_swatch(tm_exact.get(norm_primary) or [], sup_norm)
                    if hit:
                        return self.build_drive_api_url(hit.file_id)
                    cl_single = _strip_swatch_supplier_suffix(norm_primary)
                    hit = self._pick_best_swatch(tm_clean.get(cl_single) or [], sup_norm)
                    if hit:
                        return self.build_drive_api_url(hit.file_id)
                if norm_kind == "tela_madera":
                    return None

            clean_primary = _strip_swatch_supplier_suffix(norm_primary)
            nopref_primary = re.sub(r"^(?:TELA|MADERA|ACABADO|MATERIAL)\s+", "", clean_primary).strip() or clean_primary

            exact_queries: List[str] = []
            if sup_norm:
                exact_queries.append(f"{norm_primary} {sup_norm}")
                if nopref_primary != norm_primary:
                    exact_queries.append(f"{nopref_primary} {sup_norm}")
            exact_queries.append(norm_primary)
            if nopref_primary not in exact_queries:
                exact_queries.append(nopref_primary)

            clean_queries: List[str] = []
            for cq in (clean_primary, nopref_primary):
                if cq and cq not in clean_queries:
                    clean_queries.append(cq)

            if norm_kind in ("tela", "madera", "material"):
                primary_tags = [norm_kind]
                fallback_tags = [t for t in ("tela", "madera", "material", "tela_madera") if t != norm_kind]
            elif norm_kind == "acabado":
                primary_tags = ["madera", "material"]
                fallback_tags = ["tela", "tela_madera"]
            else:
                primary_tags = ["tela", "madera", "material", "tela_madera"]
                fallback_tags = []

            for tag_group in (primary_tags, fallback_tags):
                for tag in tag_group:
                    ex_map = self._drive_swatch_map.get(tag) or {}
                    for eq in exact_queries:
                        hit = self._pick_best_swatch(ex_map.get(eq) or [], sup_norm)
                        if hit:
                            return self.build_drive_api_url(hit.file_id)
                for tag in tag_group:
                    cl_map = self._drive_swatch_clean_map.get(tag) or {}
                    for cq in clean_queries:
                        hit = self._pick_best_swatch(cl_map.get(cq) or [], sup_norm)
                        if hit:
                            return self.build_drive_api_url(hit.file_id)

        return None

    # ------------------------------------------------------------------
    # Persistencia e hidratación local de metadatos en SQLite (`photo_index_cache`, 0 bytes de imagen)
    # ------------------------------------------------------------------

    def persist_to_db(self, db_path_or_conn: Any, *, allow_empty: bool = False) -> int:
        """Persiste en `photo_index_cache` los metadatos en RAM (Drive + árbol GitHub + referencias MCP)."""
        if db_path_or_conn is None:
            return 0
        from db import get_connection, save_photo_index_snapshot

        with self._lock:
            ts = self._drive_last_scan_iso or self._last_sync_iso or self._mcp_refs_last_sync_iso
            rows: List[Dict[str, Any]] = []
            for entry in self._drive_by_file_id.values():
                rows.append(
                    {
                        "source": "drive",
                        "folder_tag": entry.folder_tag,
                        "key_name": "",
                        "file_id": entry.file_id,
                        "url": "",
                        "stem": entry.stem,
                        "width": entry.width,
                        "height": entry.height,
                        "file_size": entry.file_size,
                        "thumbnail_url": entry.thumbnail_url,
                        "is_finish": 1 if entry.is_finish else 0,
                    }
                )
            for norm_k, kind_map in self._by_key.items():
                for kind, (ts_num, rel_p) in kind_map.items():
                    rows.append(
                        {
                            "source": "github_tree",
                            "folder_tag": kind,
                            "key_name": norm_k,
                            "file_id": "",
                            "url": rel_p,
                            "stem": rel_p,
                            "width": int(ts_num or 0),
                            "height": 0,
                            "file_size": 0,
                            "thumbnail_url": "",
                            "is_finish": 1 if kind == "finish" else 0,
                        }
                    )
            for sku, uval in self._mcp_product_url_by_sku.items():
                rows.append({"source": "mcp_ref", "folder_tag": "product_url", "key_name": sku, "url": uval, "is_finish": 0})
            for sku, uval in self._mcp_finish_url_by_sku.items():
                rows.append({"source": "mcp_ref", "folder_tag": "finish_url", "key_name": sku, "url": uval, "is_finish": 1})
            for sku, fid in self._mcp_product_drive_by_sku.items():
                rows.append({"source": "mcp_ref", "folder_tag": "product_drive", "key_name": sku, "file_id": fid, "is_finish": 0})
            for sku, fid in self._mcp_finish_drive_by_sku.items():
                rows.append({"source": "mcp_ref", "folder_tag": "finish_drive", "key_name": sku, "file_id": fid, "is_finish": 1})
            for sku, g_list in self._mcp_gallery_by_sku.items():
                for g_url in g_list:
                    rows.append({"source": "mcp_ref", "folder_tag": "gallery_url", "key_name": sku, "url": g_url, "is_finish": 0})

        if not rows and not allow_empty:
            return 0

        if hasattr(db_path_or_conn, "execute"):
            return save_photo_index_snapshot(db_path_or_conn, rows, updated_at=ts)

        conn = get_connection(db_path_or_conn, reuse=False)
        try:
            return save_photo_index_snapshot(conn, rows, updated_at=ts)
        finally:
            conn.close()

    def hydrate_from_db(self, db_path_or_conn: Any) -> int:
        """Hidrata el índice en RAM desde `photo_index_cache` de SQLite (<50ms, 0 llamadas de red)."""
        if db_path_or_conn is None:
            return 0
        from db import get_connection, load_photo_index_snapshot

        if hasattr(db_path_or_conn, "execute"):
            raw_rows = load_photo_index_snapshot(db_path_or_conn)
        else:
            p = Path(db_path_or_conn)
            if not p.exists():
                return 0
            conn = get_connection(p, reuse=False)
            try:
                raw_rows = load_photo_index_snapshot(conn)
            finally:
                conn.close()

        if not raw_rows:
            return 0

        drive_entries: List[DrivePhotoEntry] = []
        gh_paths: List[str] = []
        prod_urls: Dict[str, str] = {}
        fin_urls: Dict[str, str] = {}
        prod_fids: Dict[str, str] = {}
        fin_fids: Dict[str, str] = {}
        gal_map: Dict[str, List[str]] = defaultdict(list)
        compact_to_sku: Dict[str, str] = {}
        latest_ts: Optional[str] = None

        for r in raw_rows:
            src = str(r.get("source") or "")
            upd = str(r.get("updated_at") or "").strip()
            if upd and (latest_ts is None or upd > latest_ts):
                latest_ts = upd

            if src == "drive":
                fid = str(r.get("file_id") or "").strip()
                if not fid:
                    continue
                drive_entries.append(
                    DrivePhotoEntry(
                        file_id=fid,
                        stem=str(r.get("stem") or ""),
                        file_size=int(r.get("file_size") or 0),
                        width=int(r.get("width") or 0),
                        height=int(r.get("height") or 0),
                        thumbnail_url=str(r.get("thumbnail_url") or ""),
                        is_finish=bool(r.get("is_finish")),
                        folder_tag=str(r.get("folder_tag") or ""),
                    )
                )
            elif src == "github_tree":
                rel_p = str(r.get("url") or r.get("stem") or "").strip()
                if rel_p:
                    gh_paths.append(rel_p)
            elif src == "mcp_ref":
                sku = str(r.get("key_name") or "").strip().upper()
                tag = str(r.get("folder_tag") or "").strip()
                if not sku:
                    continue
                comp = re.sub(r"[^A-Z0-9]", "", sku)
                if comp and comp not in compact_to_sku:
                    compact_to_sku[comp] = sku
                if tag == "product_url" and r.get("url"):
                    prod_urls[sku] = str(r["url"])
                elif tag == "finish_url" and r.get("url"):
                    fin_urls[sku] = str(r["url"])
                elif tag == "product_drive" and r.get("file_id"):
                    prod_fids[sku] = str(r["file_id"])
                elif tag == "finish_drive" and r.get("file_id"):
                    fin_fids[sku] = str(r["file_id"])
                elif tag == "gallery_url" and r.get("url"):
                    u = str(r["url"])
                    if u not in gal_map[sku]:
                        gal_map[sku].append(u)

        now_ts = time.time()
        if drive_entries:
            self._index_drive_entries(drive_entries, scan_iso=latest_ts, scan_ts=now_ts)

        with self._lock:
            if gh_paths:
                self._index_paths(gh_paths)
                self._last_sync_ts = now_ts
                self._last_sync_iso = latest_ts
            if prod_urls or fin_urls or prod_fids or fin_fids or gal_map:
                self._mcp_product_url_by_sku = prod_urls
                self._mcp_finish_url_by_sku = fin_urls
                self._mcp_product_drive_by_sku = prod_fids
                self._mcp_finish_drive_by_sku = fin_fids
                self._mcp_gallery_by_sku = dict(gal_map)
                self._mcp_compact_to_sku = compact_to_sku
                self._mcp_refs_last_sync_iso = latest_ts

        return len(raw_rows)


_DEFAULT_PHOTO_INDEX = GitHubPhotoIndex()


def get_photo_index() -> GitHubPhotoIndex:
    return _DEFAULT_PHOTO_INDEX


def get_drive_service(*args: Any, **kwargs: Any) -> Any:
    return _DEFAULT_PHOTO_INDEX.get_drive_service(*args, **kwargs)


def get_photos_for_product(
    sku: str = "",
    *,
    photo_key: Optional[str] = None,
    supplier_sku: Optional[str] = None,
    product_name: str = "",
    supplier_name: str = "",
    auto_sync: bool = True,
) -> Dict[str, Any]:
    return _DEFAULT_PHOTO_INDEX.get_photos_for_product(
        sku,
        photo_key=photo_key,
        supplier_sku=supplier_sku,
        product_name=product_name,
        supplier_name=supplier_name,
        auto_sync=auto_sync,
    )


def lookup_swatch_url(
    name: str,
    kind: str = "",
    secondary_name: str = "",
    supplier_name: str = "",
) -> Optional[str]:
    return _DEFAULT_PHOTO_INDEX.lookup_swatch_url(
        name,
        kind=kind,
        secondary_name=secondary_name,
        supplier_name=supplier_name,
    )


def persist_to_db(db_path_or_conn: Any, *, allow_empty: bool = False) -> int:
    return _DEFAULT_PHOTO_INDEX.persist_to_db(db_path_or_conn, allow_empty=allow_empty)


def hydrate_from_db(db_path_or_conn: Any) -> int:
    return _DEFAULT_PHOTO_INDEX.hydrate_from_db(db_path_or_conn)


def get_status(*, not_modified: Optional[bool] = None) -> Dict[str, Any]:
    return _DEFAULT_PHOTO_INDEX.get_status(not_modified=not_modified)


def sync_now(*args: Any, **kwargs: Any) -> Dict[str, Any]:
    return _DEFAULT_PHOTO_INDEX.sync_now(*args, **kwargs)


def load_mcp_photo_references(mcp_catalog: Optional[Dict[str, Any]] = None) -> Dict[str, int]:
    return _DEFAULT_PHOTO_INDEX.load_mcp_photo_references(mcp_catalog)


def get_drive_thumbnail_bytes(
    file_id: str,
    *,
    max_size: Tuple[int, int] = THUMBNAIL_MAX_SIZE,
) -> Optional[Tuple[bytes, str]]:
    return _DEFAULT_PHOTO_INDEX.get_drive_thumbnail_bytes(file_id, max_size=max_size)


def get_local_thumbnail_bytes(
    rel_path: str,
    *,
    max_size: Tuple[int, int] = THUMBNAIL_MAX_SIZE,
) -> Optional[Tuple[bytes, str]]:
    return _DEFAULT_PHOTO_INDEX.get_local_thumbnail_bytes(rel_path, max_size=max_size)


