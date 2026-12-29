"""Conector 100% SOLO LECTURA para extraer catálogo, precios, inventario e histórico real desde SMueblería ERP.

Reglas de seguridad:
- SOLO ejecuta operaciones SOAP de consulta de la lista blanca estricta (`ALLOWED_SMUEBLERIA_READONLY_OPS`):
  1. `ObtenerProductosInventariosSucursalesTodos` (catálogo + existencias por sucursal/almacén).
  2. `ObtenerReporteListaPrecios` (precios de lista, costos y descuentos vigentes).
  3. `ObtenerReporteProductosVentas` (histórico de ventas reales por partida, 24 meses).
- Cualquier operación fuera de esta lista blanca lanza `PermissionError`.
- NO existe ningún método de escritura, creación, edición o borrado.
- Lee credenciales únicamente en tiempo de ejecución desde variables de entorno o
  `PROMOCION/.env` -> `SMUEBLERIA_ENV_PATH` (en `CREDENCIALES`, solo lectura).
- Nunca registra ni devuelve contraseñas ni tokens.
"""

from __future__ import annotations

import io
import json
import os
import re
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from xml.sax.saxutils import escape as xml_escape

import requests
from dotenv import dotenv_values

SOAP_URL = "https://sistema.smuebleria.com/smuebleriaservice.svc"
ALLOWED_SMUEBLERIA_READONLY_OPS = frozenset(
    {
        "ObtenerProductosInventariosSucursalesTodos",
        "ObtenerReporteListaPrecios",
        "ObtenerReporteProductosVentas",
    }
)
TOKEN_TTL_SECONDS = 20 * 60

_PARENTS = Path(__file__).resolve().parents
ROOT_PROMOCION_ENV: Optional[Path] = (_PARENTS[2] / ".env") if len(_PARENTS) > 2 else None

# Mapeo de sucursales SMueblería -> código interno de tienda o almacén no vendible
STORE_BRANCH_MAP: Dict[str, str] = {
    "CREATA PUERTO CANCUN": "PC",
    "CREATA LIVING PLAYA": "PLA",
    "CREATA LIVING COLOSIO": "COL",
    "CASA CREATA BONAMPAK": "CC",
}

NON_STORE_LOCATION_MAP: Dict[str, str] = {
    "CEDIS": "CEDIS",
    "REZAGADOS": "REZAGADOS",
    "REPARACIONES": "REPARACIONES",
    "OUTLET COLOSIO": "OUTLET",
    "INCOMPLETOS": "INCOMPLETOS",
    "GARANTÍAS": "GARANTIAS",
    "GARANTIAS": "GARANTIAS",
    "MERMAS": "MERMAS",
    "CONSIGNAS SHOWROOM Y PRESTAMO CLIENTE": "CONSIGNAS",
}

# Almacenes excluidos de inventario vendible/migración (PM Sec. 18)
EXCLUDED_BRANCHES = {
    "TRANSITO PENDIENTE ELIMINAR",
    "ADMINISTRACION",
    "CLIENTES",
    "PRESTAMOS",
    "TRANSITO TIENDAS",
}

# Homologación de categorías a nombres canónicos en español (alineados a capacidades y parámetros)
RAMA_CANONICAL_MAP: Dict[str, str] = {
    "SALAS": "Salas",
    "SALA": "Salas",
    "SALA MODULAR": "Salas",
    "SILLON": "Salas",
    "COMEDORES": "Comedores",
    "COMEDOR": "Comedores",
    "RECAMARAS": "Recámaras",
    "RECAMARA": "Recámaras",
    "MUEBLES PARA BEBE": "Recámaras",
    "AUXILIARES": "Auxiliares",
    "MUEBLE AUXILIAR": "Auxiliares",
    "LIBRERO": "Auxiliares",
    "CREDENZA": "Auxiliares",
    "EXTERIOR": "Exterior",
    "MESAS DE SALA": "Mesas de sala",
    "MESAS DE SALAS": "Mesas de sala",
    "LAMPARAS": "Lámparas",
    "LAMPARA": "Lámparas",
    "ILUMINACION": "Lámparas",
    "TAPETES": "Tapetes",
    "TAPETE": "Tapetes",
    "ESPEJOS": "Espejos",
    "ESPEJO": "Espejos",
    "CUADROS": "Cuadros",
    "CUADRO": "Cuadros",
    "ACCESORIOS DECORATIVOS": "Accesorios decorativos",
    "ACCESORIO DECORATIVO": "Accesorios decorativos",
    "ACCESORIOS": "Accesorios decorativos",
    "ACCESORIO": "Accesorios decorativos",
    "DECORATIVO": "Accesorios decorativos",
    "ESCULTURA": "Accesorios decorativos",
    "COJINES DECORATIVOS": "Cojines decorativos",
    "COJIN DECORATIVO": "Cojines decorativos",
    "BLANCOS": "Blancos",
    "MACETAS": "Macetas",
    "MACETA": "Macetas",
    "PLANTAS ARTIFICIALES": "Plantas artificiales",
    "PLANTAS ARTIFICALES": "Plantas artificiales",
    "PLATAS ARTIFICALES": "Plantas artificiales",
    "PLANTA ARTIFICIAL": "Plantas artificiales",
    "PLANTAS ARITIFICIALES": "Plantas artificiales",
    "OFICINA": "Oficina",
    "ESCRITORIO": "Oficina",
    "DECORATIVOS MESA": "Decorativos mesa",
    "UTENSILIOS COMEDOR": "Utensilios comedor",
    "ACCESORIOS COMEDOR": "Utensilios comedor",
    "MUEBLE ESPECIAL PROYECTO": "Mueble especial proyecto",
    "PRODUCTO ESPECIAL": "Mueble especial proyecto",
    "TELAS": "Telas",
    "TELA": "Telas",
    "PERSIANAS Y CORTINAS": "Persianas y cortinas",
    "PISOS": "Pisos",
    "PRODUCTOS BODEGA": "Productos bodega",
    "REVESTIMIENTOS DE PARED": "Revestimientos de pared",
    "REBESTIMIENTOS DE PARED": "Revestimientos de pared",
}


def _norm_upper(text: str) -> str:
    cleaned = " ".join((text or "").strip().split())
    if not cleaned:
        return ""
    decomposed = unicodedata.normalize("NFD", cleaned)
    no_accents = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    return no_accents.upper()


def canonicalize_category(rama: str, categoria: str = "") -> str:
    """Unifica duplicados/typos de SMueblería a una sola categoría canónica (PM Sec. 18)."""
    rk = _norm_upper(rama)
    if rk:
        if rk in RAMA_CANONICAL_MAP:
            return RAMA_CANONICAL_MAP[rk]
        if ("PLANTA" in rk or "PLATA" in rk) and "ARTIF" in rk:
            return "Plantas artificiales"
        if "REBESTIMIENTO" in rk or "REVESTIMIENTO" in rk:
            return "Revestimientos de pared"
        return rk.capitalize()

    ck = _norm_upper(categoria)
    if not ck:
        return "Sin categoría"
    if ck in RAMA_CANONICAL_MAP:
        return RAMA_CANONICAL_MAP[ck]
    if "FUNDA" in ck or "COJIN" in ck:
        return "Cojines decorativos"
    if any(w in ck for w in ("SALA", "SOFA", "SILLON", "LOVE SEAT", "CHAISE")):
        return "Salas"
    if any(w in ck for w in ("CABECERA", "BASE DE CAMA", "CAMA", "BURO", "COMODA")):
        return "Recámaras"
    if any(w in ck for w in ("COMEDOR", "SILLA", "BANCO")):
        return "Comedores"
    if "TAPETE" in ck:
        return "Tapetes"
    if "MESA" in ck:
        return "Mesas de sala"
    if any(w in ck for w in ("CONSOLA", "CREDENZA", "BUFFET", "LIBRERO")):
        return "Auxiliares"
    if "LAMPARA" in ck or "CANDIL" in ck:
        return "Lámparas"
    if "ESPEJO" in ck:
        return "Espejos"
    if "CUADRO" in ck:
        return "Cuadros"
    if "MACETA" in ck:
        return "Macetas"
    if any(w in ck for w in ("TELA", "TELFOR", "TEL-FOR", "TELART", "MAQFOR")):
        return "Telas"
    return "Accesorios decorativos"


def parse_modelo_siglas(raw_model: str, fallback_name: str = "") -> Dict[str, Any]:
    """Separa siglas heredadas del campo Modelo según tabla de Prompt Maestro Sec. 18 (p. 31-32)."""
    text = " ".join((raw_model or "").strip().split())
    up = _norm_upper(text)

    is_top_manual: Optional[int] = None
    status = "Sin definir"
    formats: List[str] = []

    if not up:
        return {
            "clean_model": "",
            "status": "Sin definir",
            "formats": [],
            "is_top_manual": None,
            "sigla_detected": False,
        }

    working = text
    # 1. Prefijo T1 (Top fijado a mano)
    if re.match(r"^T1\b", up):
        is_top_manual = 1
        working = re.sub(r"(?i)^T1\s*[-_/]?\s*", "", working).strip()
        up = _norm_upper(working)

    # 2. Detección de siglas de exhibición maestra / prueba / complemento / rezagado / casa
    sigla_rules: List[Tuple[str, str, List[str]]] = [
        (r"^PEMCL\b", "Prueba", ["Living"]),
        (r"^PEMC\b", "Prueba", ["Creata"]),
        (r"^PEMA\b", "Prueba", ["Creata", "Living"]),
        (r"^EMCL\b", "Maestra", ["Living"]),
        (r"^EMC\b", "Maestra", ["Creata"]),
        (r"^EMA\b", "Maestra", ["Creata", "Living"]),
        (r"^BUCL\b", "Complemento", ["Living"]),
        (r"^BUC\b", "Complemento", ["Creata"]),
        (r"^BUA\b", "Complemento", ["Creata", "Living"]),
        (r"^CASA\s+CREATA\b", "Maestra", ["Casa"]),
        (r"^REZ(?:AGADO)?\b", "Rezagado", ["Creata", "Living"]),
        (r"^OUTLET\b", "Outlet", ["Living"]),
        (r"^DESCONTINUADO\b", "Baja", ["Creata"]),
        (r"^PENDIENTE\b", "Sin definir", ["Creata"]),
    ]
    sigla_detected = False
    for pattern, st, fmts in sigla_rules:
        if re.search(pattern, up):
            status = st
            formats = list(fmts)
            working = re.sub(pattern, "", working, flags=re.IGNORECASE).strip(" -_/")
            sigla_detected = True
            break

    # Detectar mención secundaria de CASA CREATA dentro del texto
    if re.search(r"\bCASA\s+CREATA\b", _norm_upper(working)):
        if "Casa" not in formats:
            formats.append("Casa")
        working = re.sub(r"(?i)\bCASA\s+CREATA\b", "", working).strip(" -_/")
        sigla_detected = True

    clean_model = " ".join(working.split()).strip()
    if not clean_model:
        clean_model = text if not sigla_detected else ""

    return {
        "clean_model": clean_model,
        "status": status,
        "formats": formats,
        "is_top_manual": is_top_manual,
        "sigla_detected": sigla_detected,
    }


def _to_float(raw: Optional[str]) -> float:
    if not raw:
        return 0.0
    try:
        return float(str(raw).strip().replace(",", "").replace("$", ""))
    except ValueError:
        return 0.0


class SMuebleriaReadOnlyClient:
    """Cliente SOAP 100% SOLO LECTURA para SMueblería ERP."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._session = requests.Session()
        self._session.headers.update({"User-Agent": "CREATA-Panel-Maestro-RO/1.0"})
        self._token: str = ""
        self._user_id: str = "38954"
        self._token_ts: float = 0.0

    def _resolve_credentials_source(self) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        url = os.getenv("SMUEBLERIA_URL", "").strip()
        user = os.getenv("SMUEBLERIA_USER", "").strip("'\" ")
        pwd = os.getenv("SMUEBLERIA_PASS", "").strip("'\" ")
        if url and user and pwd:
            return url, user, pwd

        env_path = os.getenv("SMUEBLERIA_ENV_PATH", "").strip()
        if not env_path and ROOT_PROMOCION_ENV is not None and ROOT_PROMOCION_ENV.is_file():
            root_vals = dotenv_values(str(ROOT_PROMOCION_ENV))
            env_path = (root_vals.get("SMUEBLERIA_ENV_PATH") or "").strip()

        if env_path and os.path.isfile(env_path):
            vals = dotenv_values(env_path)
            url = url or (vals.get("SMUEBLERIA_URL") or "").strip()
            user = user or (vals.get("SMUEBLERIA_USER") or "").strip("'\" ")
            pwd = pwd or (vals.get("SMUEBLERIA_PASS") or "").strip("'\" ")

        return (url or None), (user or None), (pwd or None)

    def has_credentials(self) -> bool:
        url, user, pwd = self._resolve_credentials_source()
        return bool(url and user and pwd)

    def _login(self) -> Tuple[str, str]:
        url, user, pwd = self._resolve_credentials_source()
        if not (url and user and pwd):
            raise RuntimeError("Faltan credenciales de SMueblería (solo lectura).")

        login_sess = requests.Session()
        login_sess.headers.update({"User-Agent": "CREATA-Panel-Maestro-RO/1.0"})
        resp_get = login_sess.get(url, timeout=(15, 60))
        resp_get.raise_for_status()

        fields: Dict[str, str] = {}
        for inp in re.findall(r"<input[^>]+>", resp_get.text, re.I):
            nm = re.search(r'name=["\']([^"\']+)["\']', inp, re.I)
            vl = re.search(r'value=["\']([^"\']*)["\']', inp, re.I)
            tp = re.search(r'type=["\']([^"\']+)["\']', inp, re.I)
            if not nm:
                continue
            if tp and tp.group(1).lower() in ("checkbox", "image", "submit"):
                continue
            fields[nm.group(1)] = vl.group(1) if vl else ""

        fields["CampoCorreoElectronico"] = user
        fields["CampoCorreoElectronico_ClientState"] = json.dumps(
            {
                "enabled": True,
                "emptyMessage": "",
                "validationText": user,
                "valueAsString": user,
                "lastSetTextBoxValue": user,
            }
        )
        fields["CampoContrasena"] = pwd
        fields["CampoContrasena_ClientState"] = json.dumps(
            {
                "enabled": True,
                "emptyMessage": "",
                "validationText": pwd,
                "valueAsString": pwd,
                "lastSetTextBoxValue": pwd,
            }
        )
        fields["BotonValidar.x"] = "15"
        fields["BotonValidar.y"] = "15"

        resp_post = login_sess.post(url, data=fields, timeout=(15, 60), allow_redirects=True)
        resp_post.raise_for_status()

        match = re.search(r'name=["\']InitParams["\']\s+value=["\']([^"\']+)["\']', resp_post.text, re.I)
        if not match:
            raise RuntimeError("No se pudo iniciar sesión de solo lectura en SMueblería.")

        kv = dict(part.split("=", 1) for part in match.group(1).split(",") if "=" in part)
        token = kv.get("Token", "").strip()
        uid = kv.get("IdUsuario", "38954").strip()
        if not token:
            raise RuntimeError("Sesión SMueblería sin token válido.")

        self._session = login_sess
        self._token = token
        self._user_id = uid
        self._token_ts = time.monotonic()
        return token, uid

    def _get_token(self, force_refresh: bool = False) -> Tuple[str, str]:
        with self._lock:
            expired = (time.monotonic() - self._token_ts) >= TOKEN_TTL_SECONDS
            if force_refresh or not self._token or expired:
                return self._login()
            return self._token, self._user_id

    def _refresh_token_if_stale(self, failed_token: str) -> Tuple[str, str]:
        """Refresca el token bajo lock evitando estampida de logins concurrentes en ThreadPoolExecutor."""
        with self._lock:
            expired = (time.monotonic() - self._token_ts) >= TOKEN_TTL_SECONDS
            if not self._token or expired or self._token == failed_token:
                return self._login()
            return self._token, self._user_id

    def _snapshot_cookies_and_headers(self) -> Tuple[Dict[str, str], Dict[str, str]]:
        with self._lock:
            cookies = dict(self._session.cookies.get_dict())
            headers = dict(self._session.headers)
        return cookies, headers

    @staticmethod
    def _build_readonly_envelope(op_name: str, body_inner_xml: str) -> bytes:
        """Construye el sobre SOAP exclusivamente para operaciones de `ALLOWED_SMUEBLERIA_READONLY_OPS`."""
        if op_name not in ALLOWED_SMUEBLERIA_READONLY_OPS:
            raise PermissionError(
                f"Operación bloqueada: el conector SMueblería es 100% SOLO LECTURA ('{op_name}' prohibida)."
            )
        action = f"http://tempuri.org/ISMuebleriaService/{op_name}"
        envelope = f"""<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" xmlns:a="http://www.w3.org/2005/08/addressing">
  <s:Header>
    <a:Action s:mustUnderstand="1">{action}</a:Action>
    <a:To s:mustUnderstand="1">{SOAP_URL}</a:To>
  </s:Header>
  <s:Body>
    <{op_name} xmlns="http://tempuri.org/">
      {body_inner_xml}
    </{op_name}>
  </s:Body>
</s:Envelope>"""
        return envelope.encode("utf-8")

    def _call_readonly_op(self, op_name: str, body_inner_xml: str, *, timeout: Tuple[int, int] = (10, 60)) -> requests.Response:
        """Ejecuta exclusivamente operaciones SOAP de la lista blanca de SOLO LECTURA."""
        payload = self._build_readonly_envelope(op_name, body_inner_xml)
        with self._lock:
            return self._session.post(
                SOAP_URL,
                data=payload,
                headers={"Content-Type": "application/soap+xml; charset=utf-8"},
                timeout=timeout,
            )

    def _call_readonly_soap(self, token: str, uid: str) -> requests.Response:
        body = (
            f"<ClaveServicio>{xml_escape(str(token))}</ClaveServicio>"
            f"<IdUsuario>{xml_escape(str(uid))}</IdUsuario>"
            "<Filtro></Filtro>"
        )
        return self._call_readonly_op("ObtenerProductosInventariosSucursalesTodos", body, timeout=(10, 45))

    def _execute_readonly_with_retry(self, op_name: str, body_builder, *, timeout: Tuple[int, int] = (10, 60)) -> requests.Response:
        token, uid = self._get_token()
        resp = self._call_readonly_op(op_name, body_builder(token, uid), timeout=timeout)
        if resp.status_code != 200 or b":Fault>" in resp.content or b"<Fault>" in resp.content:
            token, uid = self._refresh_token_if_stale(token)
            resp = self._call_readonly_op(op_name, body_builder(token, uid), timeout=timeout)
        resp.raise_for_status()
        return resp

    def fetch_price_list(self) -> Dict[str, Dict[str, Any]]:
        """Extrae en SOLO LECTURA la lista completa de precios y costos (`ObtenerReporteListaPrecios`).

        Nota: Los montos en SMueblería vienen con IVA 16%; la conversión ÷1.16 se aplica al cargar.
        """
        resp = self._execute_readonly_with_retry(
            "ObtenerReporteListaPrecios",
            lambda token, uid: (
                f"<ClaveServicio>{xml_escape(str(token))}</ClaveServicio>"
                f"<IdUsuario>{xml_escape(str(uid))}</IdUsuario>"
                "<Proveedor></Proveedor><TipoMueble></TipoMueble>"
                "<Modelo></Modelo><Producto></Producto><Sucursal></Sucursal>"
            ),
            timeout=(10, 60),
        )
        prices: Dict[str, Dict[str, Any]] = {}
        for _, elem in ET.iterparse(io.BytesIO(resp.content), events=("end",)):
            if not elem.tag.endswith("ReporteListaPrecios"):
                continue
            f = {child.tag.split("}")[-1]: (child.text or "").strip() for child in elem}
            elem.clear()
            sku = f.get("Clave", "").strip().upper()
            if not sku:
                continue
            precio = _to_float(f.get("Precio"))
            costo = _to_float(f.get("Costo"))
            raw_desc = _to_float(f.get("Descuento"))
            # SMueblería devuelve Descuento como fracción decimal (0.2500 = 25%, 0.3000 = 30%)
            desc_pct = round(raw_desc * 100.0, 2) if 0.0 < raw_desc <= 1.0 else round(max(0.0, raw_desc), 2)
            prev = prices.get(sku)
            # Conservar el registro con precio > 0 (y mayor completitud de costo/descuento) cuando haya duplicados
            should_replace = (
                prev is None
                or (precio > 0 and prev["list_price_with_iva"] <= 0)
                or (precio > 0 and precio == prev["list_price_with_iva"] and costo > 0 and prev["cost_with_iva"] <= 0)
                or (precio > 0 and precio == prev["list_price_with_iva"] and desc_pct > 0 and prev["discount_pct"] <= 0)
            )
            if should_replace:
                prices[sku] = {
                    "sku": sku,
                    "name": f.get("Nombre", "").strip(),
                    "supplier_name": f.get("Proveedor", "").strip(),
                    "catalog_subcategory": f.get("Categoria", "").strip(),
                    "raw_rama": f.get("Rama", "").strip(),
                    "raw_model": f.get("Modelo", "").strip(),
                    "list_price_with_iva": precio,
                    "cost_with_iva": costo,
                    "discount_pct": desc_pct,
                }
        return prices

    def fetch_sales_history(
        self,
        *,
        months: int = 24,
        as_of: Optional[date] = None,
        chunk_days: int = 62,
        max_workers: int = 4,
    ) -> Dict[str, Any]:
        """Extrae en SOLO LECTURA el histórico de ventas por partida (`ObtenerReporteProductosVentas`).

        Divide el rango en bloques disjuntos de ~2 meses y consulta en paralelo (solo lectura).
        SMueblería excluye automáticamente cancelaciones y devoluciones de este reporte
        (viven en `ObtenerReporteVentasCanceladasProductos`), por lo que las partidas son netas.
        Montos brutos de SMueblería vienen con IVA 16% (se dividen ÷1.16 en `live_sync.py`).
        """
        t0 = time.monotonic()
        end_dt = as_of or date.today()
        start_dt = end_dt - timedelta(days=max(30, int(months) * 31))

        chunks: List[Tuple[date, date]] = []
        cur = start_dt
        while cur <= end_dt:
            nxt = min(end_dt, cur + timedelta(days=chunk_days - 1))
            chunks.append((cur, nxt))
            cur = nxt + timedelta(days=1)

        self._get_token()
        non_sale_order_types = {"PRESTAMOS", "ELIMINACION POR AJUSTE"}
        worker_tls = threading.local()

        def _get_worker_session() -> requests.Session:
            ws = getattr(worker_tls, "session", None)
            if ws is None:
                ws = requests.Session()
                worker_tls.session = ws
            cookies, base_headers = self._snapshot_cookies_and_headers()
            ws.headers.update(base_headers)
            if cookies:
                ws.cookies.update(cookies)
            return ws

        def _fetch_one_chunk(c_start: date, c_end: date) -> Tuple[List[Dict[str, Any]], int, int, int, int, int]:
            s_iso = xml_escape(f"{c_start.strftime('%Y-%m-%d')}T00:00:00")
            e_iso = xml_escape(f"{c_end.strftime('%Y-%m-%d')}T23:59:59")

            def _do_post(tok: str, u_id: str) -> requests.Response:
                body = (
                    f"<ClaveServicio>{xml_escape(str(tok))}</ClaveServicio>"
                    f"<IdUsuario>{xml_escape(str(u_id))}</IdUsuario>"
                    "<Proveedor></Proveedor><TipoMueble></TipoMueble><Modelo></Modelo>"
                    "<Producto></Producto><Empleado></Empleado><Cliente></Cliente>"
                    "<EstatusVenta></EstatusVenta>"
                    f"<FechaInicio>{s_iso}</FechaInicio><FechaFin>{e_iso}</FechaFin>"
                    "<IdVenta></IdVenta><Facturado></Facturado><TipoVenta></TipoVenta><Sucursal></Sucursal>"
                )
                payload = self._build_readonly_envelope("ObtenerReporteProductosVentas", body)
                ws = _get_worker_session()
                return ws.post(
                    SOAP_URL,
                    data=payload,
                    headers={
                        "Content-Type": "application/soap+xml; charset=utf-8",
                        "User-Agent": "CREATA-Panel-Maestro-RO/1.0",
                    },
                    timeout=(10, 90),
                )

            cur_tok, cur_uid = self._get_token()
            resp = _do_post(cur_tok, cur_uid)
            if resp.status_code != 200 or b":Fault>" in resp.content or b"<Fault>" in resp.content:
                refreshed_tok, refreshed_uid = self._refresh_token_if_stale(cur_tok)
                resp = _do_post(refreshed_tok, refreshed_uid)
            resp.raise_for_status()

            c_sales: List[Dict[str, Any]] = []
            c_raw = c_svc = c_other = c_proj = c_non_sale = 0
            for _, elem in ET.iterparse(io.BytesIO(resp.content), events=("end",)):
                if not elem.tag.endswith("ReporteVentasProductos2"):
                    continue
                c_raw += 1
                f = {child.tag.split("}")[-1]: (child.text or "").strip() for child in elem if len(child) == 0}
                elem.clear()

                sku = f.get("Clave", "").strip().upper()
                if not sku:
                    continue

                estatus_up = _norm_upper(f.get("Estatus", ""))
                tipo_orden_up = _norm_upper(f.get("TipoOrden", ""))
                if estatus_up == "INFORMATIVO" or tipo_orden_up in non_sale_order_types:
                    c_non_sale += 1
                    continue

                rama_up = _norm_upper(f.get("Rama", ""))
                tipo_art_up = _norm_upper(f.get("TipoArticulo", ""))
                if (
                    rama_up == "SERVICIOS"
                    or "SERVICIO" in tipo_art_up
                    or sku in ("10", "SERVAR")
                    or sku.startswith("INSTA")
                ):
                    c_svc += 1
                    continue

                suc_up = _norm_upper(f.get("Sucursal", ""))
                store_code = STORE_BRANCH_MAP.get(suc_up)
                channel = "Tienda"
                if store_code is None:
                    if "PROYECTO" in suc_up:
                        channel = "Proyecto"
                        store_code = "PC"
                        c_proj += 1
                    else:
                        c_other += 1
                        continue

                units = _to_float(f.get("Vendidos"))
                if units == 0.0:
                    continue
                line_sales_iva = _to_float(f.get("Ventas"))
                line_cost_iva = _to_float(f.get("Costo"))
                fecha_raw = f.get("Fecha", "").strip()
                sale_date = fecha_raw[:10] if len(fecha_raw) >= 10 else ""
                if not sale_date:
                    continue

                largo = _to_float(f.get("Largo"))
                ancho = _to_float(f.get("Ancho"))
                alto = _to_float(f.get("Alto"))
                dims = (
                    f"{int(largo) if largo.is_integer() else largo} x "
                    f"{int(ancho) if ancho.is_integer() else ancho} x "
                    f"{int(alto) if alto.is_integer() else alto} cm"
                    if (largo > 0 or ancho > 0 or alto > 0)
                    else ""
                )

                c_sales.append(
                    {
                        "sale_date": sale_date,
                        "folio": f.get("Folio", "").strip() or f"SM-{sale_date}-{c_raw}",
                        "sku": sku,
                        "store_code": store_code,
                        "channel": channel,
                        "units": units,
                        "line_sales_with_iva": line_sales_iva,
                        "line_cost_with_iva": line_cost_iva,
                        "product_name": f.get("Producto", "").strip(),
                        "raw_rama": f.get("Rama", "").strip(),
                        "catalog_subcategory": f.get("TipoArticulo", "").strip(),
                        "raw_model": f.get("Modelo", "").strip(),
                        "supplier_name": f.get("Proveedor", "").strip(),
                        "dimensions": dims,
                        "status": f.get("Estatus", "").strip(),
                        "order_type": f.get("TipoOrden", "").strip(),
                        "customer": f.get("Cliente", "").strip(),
                    }
                )
            return c_sales, c_raw, c_svc, c_other, c_proj, c_non_sale

        sales: List[Dict[str, Any]] = []
        raw_rows = skipped_services = skipped_other_branches = project_rows = skipped_non_sale = 0
        with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(chunks)))) as ex:
            futures = [ex.submit(_fetch_one_chunk, cs, ce) for cs, ce in chunks]
            for fut in as_completed(futures):
                c_sales, c_raw, c_svc, c_other, c_proj, c_ns = fut.result()
                sales.extend(c_sales)
                raw_rows += c_raw
                skipped_services += c_svc
                skipped_other_branches += c_other
                project_rows += c_proj
                skipped_non_sale += c_ns

        sales.sort(key=lambda x: (x["sale_date"], x["folio"], x["sku"]))
        distinct_skus = {x["sku"] for x in sales}

        return {
            "source": "smuebleria_sales",
            "mode": "solo_lectura",
            "operation": "ObtenerReporteProductosVentas",
            "date_from": start_dt.strftime("%Y-%m-%d"),
            "date_to": end_dt.strftime("%Y-%m-%d"),
            "chunks_fetched": len(chunks),
            "elapsed_sec": round(time.monotonic() - t0, 2),
            "raw_xml_rows": raw_rows,
            "loaded_rows": len(sales),
            "project_rows": project_rows,
            "skipped_services": skipped_services,
            "skipped_non_sale": skipped_non_sale,
            "skipped_other_branches": skipped_other_branches,
            "distinct_skus": len(distinct_skus),
            "sales": sales,
        }

    def fetch_catalog_and_inventory(self) -> Dict[str, Any]:
        """Extrae catálogo completo + existencias por ubicación (Piso, Bodega, CEDIS, no vendibles)."""
        t0 = time.monotonic()
        token, uid = self._get_token()
        resp = self._call_readonly_soap(token, uid)
        if resp.status_code != 200 or b":Fault>" in resp.content or b"<Fault>" in resp.content:
            token, uid = self._get_token(force_refresh=True)
            resp = self._call_readonly_soap(token, uid)
        resp.raise_for_status()

        products: Dict[str, Dict[str, Any]] = {}
        raw_items_count = 0
        excluded_branch_rows = 0
        branches_seen: set[str] = set()

        for _, elem in ET.iterparse(io.BytesIO(resp.content), events=("end",)):
            if not elem.tag.endswith("ProductoInventarioSucursal"):
                continue
            raw_items_count += 1
            f = {child.tag.split("}")[-1]: (child.text or "").strip() for child in elem}
            elem.clear()

            sku = f.get("Clave", "").strip().upper()
            if not sku:
                continue

            sucursal_raw = f.get("Sucursal", "").strip()
            sucursal_up = _norm_upper(sucursal_raw)
            if sucursal_raw:
                branches_seen.add(sucursal_raw)

            is_excluded_branch = sucursal_up in EXCLUDED_BRANCHES
            if is_excluded_branch:
                excluded_branch_rows += 1
                # No migramos saldos de 'Tránsito pendiente eliminar' ni administrativos (PM Sec. 18)
                continue

            store_code = STORE_BRANCH_MAP.get(sucursal_up)
            non_store_code = NON_STORE_LOCATION_MAP.get(sucursal_up)
            if not store_code and not non_store_code:
                excluded_branch_rows += 1
                continue

            entry = products.get(sku)
            if entry is None:
                raw_name = f.get("Nombre", "").strip()
                raw_rama = f.get("Rama", "").strip()
                raw_cat = f.get("Categoria", "").strip()
                raw_model = f.get("Modelo", "").strip()
                parsed_mod = parse_modelo_siglas(raw_model, fallback_name=raw_name)

                largo = _to_float(f.get("Largo"))
                ancho = _to_float(f.get("Ancho"))
                alto = _to_float(f.get("Alto"))
                dims = (
                    f"{int(largo) if largo.is_integer() else largo} x "
                    f"{int(ancho) if ancho.is_integer() else ancho} x "
                    f"{int(alto) if alto.is_integer() else alto} cm"
                    if (largo > 0 or ancho > 0 or alto > 0)
                    else ""
                )

                entry = {
                    "sku": sku,
                    "sm_id": f.get("IdProducto", ""),
                    "name": raw_name or sku,
                    "raw_rama": raw_rama,
                    "catalog_subcategory": raw_cat,
                    "category": canonicalize_category(raw_rama, raw_cat),
                    "raw_model": raw_model,
                    "model_name": parsed_mod["clean_model"],
                    "parsed_status": parsed_mod["status"],
                    "parsed_formats": parsed_mod["formats"],
                    "parsed_is_top_manual": parsed_mod["is_top_manual"],
                    "supplier_name": f.get("Proveedor", "").strip(),
                    "cost": _to_float(f.get("Costo")),
                    "dimensions": dims,
                    "description": f.get("Descripcion", "").strip(),
                    # loc_code -> [qty_physical, qty_reserved]
                    "balances": {},
                }
                products[sku] = entry
            else:
                if (not entry["cost"] or entry["cost"] <= 0) and _to_float(f.get("Costo")) > 0:
                    entry["cost"] = _to_float(f.get("Costo"))
                if not entry["supplier_name"] and f.get("Proveedor"):
                    entry["supplier_name"] = f.get("Proveedor", "").strip()
                if not entry["dimensions"]:
                    largo, ancho, alto = _to_float(f.get("Largo")), _to_float(f.get("Ancho")), _to_float(f.get("Alto"))
                    if largo > 0 or ancho > 0 or alto > 0:
                        entry["dimensions"] = f"{largo:g} x {ancho:g} x {alto:g} cm"

            exist_free = max(0.0, _to_float(f.get("Existensia")))
            piso_qty = max(0.0, _to_float(f.get("Piso")))
            asig_qty = max(0.0, _to_float(f.get("Asignado")))

            def _add_bal(loc_code: str, phys: float, resv: float) -> None:
                if phys <= 0 and resv <= 0:
                    return
                cur = entry["balances"].get(loc_code)
                if cur is None:
                    entry["balances"][loc_code] = [phys, resv]
                else:
                    cur[0] += phys
                    cur[1] += resv

            if store_code:
                # Separación real Piso vs Bodega de tienda (PM Sec. 6 y 16)
                _add_bal(f"{store_code}_PISO", piso_qty, 0.0)
                _add_bal(f"{store_code}_BOD", exist_free + asig_qty, asig_qty)
            elif non_store_code:
                _add_bal(non_store_code, exist_free + piso_qty + asig_qty, asig_qty)

        elapsed = round(time.monotonic() - t0, 2)
        return {
            "source": "smuebleria",
            "mode": "solo_lectura",
            "operation": "ObtenerProductosInventariosSucursalesTodos",
            "elapsed_sec": elapsed,
            "raw_xml_rows": raw_items_count,
            "excluded_branch_rows": excluded_branch_rows,
            "distinct_skus": len(products),
            "branches_seen": sorted(branches_seen),
            "products": products,
        }


_DEFAULT_CLIENT = SMuebleriaReadOnlyClient()


def get_smuebleria_client() -> SMuebleriaReadOnlyClient:
    return _DEFAULT_CLIENT
