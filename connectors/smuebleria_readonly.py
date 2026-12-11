"""Conector 100% SOLO LECTURA para extraer catálogo e inventario real desde SMueblería ERP.

Reglas de seguridad:
- SOLO ejecuta la operación SOAP de consulta `ObtenerProductosInventariosSucursalesTodos`.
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
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from dotenv import dotenv_values

SOAP_URL = "https://sistema.smuebleria.com/smuebleriaservice.svc"
SOAP_READONLY_ACTION = "http://tempuri.org/ISMuebleriaService/ObtenerProductosInventariosSucursalesTodos"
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
        clean_model = (fallback_name.split()[0] if fallback_name.strip() else "Sin modelo")
        return {
            "clean_model": clean_model,
            "status": "Sin definir",
            "formats": ["Creata"],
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
        clean_model = text if not sigla_detected else (fallback_name.split()[0] if fallback_name.strip() else "Sin modelo")

    return {
        "clean_model": clean_model,
        "status": status,
        "formats": formats if formats else ["Creata"],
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

        self._session = requests.Session()
        self._session.headers.update({"User-Agent": "CREATA-Panel-Maestro-RO/1.0"})
        resp_get = self._session.get(url, timeout=(10, 25))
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

        resp_post = self._session.post(url, data=fields, timeout=(10, 25), allow_redirects=True)
        resp_post.raise_for_status()

        match = re.search(r'name=["\']InitParams["\']\s+value=["\']([^"\']+)["\']', resp_post.text, re.I)
        if not match:
            raise RuntimeError("No se pudo iniciar sesión de solo lectura en SMueblería.")

        kv = dict(part.split("=", 1) for part in match.group(1).split(",") if "=" in part)
        token = kv.get("Token", "").strip()
        uid = kv.get("IdUsuario", "38954").strip()
        if not token:
            raise RuntimeError("Sesión SMueblería sin token válido.")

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

    def _call_readonly_soap(self, token: str, uid: str) -> requests.Response:
        envelope = f"""<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" xmlns:a="http://www.w3.org/2005/08/addressing">
  <s:Header>
    <a:Action s:mustUnderstand="1">{SOAP_READONLY_ACTION}</a:Action>
    <a:To s:mustUnderstand="1">{SOAP_URL}</a:To>
  </s:Header>
  <s:Body>
    <ObtenerProductosInventariosSucursalesTodos xmlns="http://tempuri.org/">
      <ClaveServicio>{token}</ClaveServicio>
      <IdUsuario>{uid}</IdUsuario>
      <Filtro></Filtro>
    </ObtenerProductosInventariosSucursalesTodos>
  </s:Body>
</s:Envelope>"""
        return self._session.post(
            SOAP_URL,
            data=envelope.encode("utf-8"),
            headers={"Content-Type": "application/soap+xml; charset=utf-8"},
            timeout=(10, 45),
        )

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
