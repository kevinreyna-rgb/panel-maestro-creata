"""Conector 100% SOLO LECTURA para Odoo 19 (JSON-RPC).

Reglas de seguridad inquebrantables:
- ÚNICAMENTE permite los métodos ORM de solo lectura `search_read`, `fields_get`, `search_count`.
- NO existe ningún método `create`, `write`, `unlink` ni ejecución arbitraria.
- Se activa automáticamente solo si están definidas las variables de entorno:
  `ODOO_URL`, `ODOO_DB`, `ODOO_USER`, `ODOO_API_KEY`.
- Si no están definidas, reporta estado limpio `"sin_credenciales"` sin errores.
"""

from __future__ import annotations

import os
import threading
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

import requests

ALLOWED_READONLY_ORM_METHODS = frozenset({"search_read", "fields_get", "search_count"})
_ALLOWED_HTTP_TEST_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _validate_odoo_url(url: str, *, has_api_key: bool = True) -> str:
    cleaned = (url or "").strip().rstrip("/")
    if not cleaned:
        return ""
    parsed = urlsplit(cleaned)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("ODOO_URL inválida: falta el host.")
    if scheme == "https":
        return cleaned
    if scheme == "http":
        if not has_api_key or host in _ALLOWED_HTTP_TEST_HOSTS:
            return cleaned
        raise ValueError(
            "ODOO_URL insegura: se exige https:// cuando se envía ODOO_API_KEY (http:// solo permitido en localhost/127.0.0.1 para pruebas)."
        )
    raise ValueError(f"Esquema no permitido en ODOO_URL: '{scheme}' (usa https://).")


class OdooReadOnlyClient:
    """Cliente JSON-RPC de SOLO LECTURA para Odoo 19."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._uid: Optional[int] = None
        self._req_id: int = 0

    def _get_config(self) -> Dict[str, Any]:
        return {
            "url": os.getenv("ODOO_URL", "").strip().rstrip("/"),
            "db": os.getenv("ODOO_DB", "").strip(),
            "user": os.getenv("ODOO_USER", "").strip(),
            "api_key": os.getenv("ODOO_API_KEY", "").strip(),
            "data_enabled": os.getenv("ODOO_DATA_ENABLED", "0").strip().lower() in ("1", "true", "yes", "si"),
        }

    def is_configured(self) -> bool:
        cfg = self._get_config()
        if not all(bool(cfg[k]) for k in ("url", "db", "user", "api_key")):
            return False
        try:
            _validate_odoo_url(str(cfg["url"]), has_api_key=bool(cfg["api_key"]))
        except ValueError:
            return False
        return True

    def is_data_enabled(self) -> bool:
        return bool(self._get_config().get("data_enabled", False))

    def get_status(self) -> Dict[str, Any]:
        """Devuelve el estado de conexión sin exponer credenciales ni tokens."""
        cfg = self._get_config()
        raw_complete = all(bool(cfg[k]) for k in ("url", "db", "user", "api_key"))
        if not raw_complete:
            missing = [k.upper() for k in ("url", "db", "user", "api_key") if not cfg[k]]
            return {
                "source": "odoo19",
                "mode": "solo_lectura",
                "status": "sin_credenciales",
                "connected": False,
                "configured": False,
                "data_enabled": False,
                "readonly_only": True,
                "allowed_methods": sorted(ALLOWED_READONLY_ORM_METHODS),
                "missing_vars": [f"ODOO_{m}" for m in missing],
                "message": "Sin credenciales completas (define ODOO_URL, ODOO_DB, ODOO_USER y ODOO_API_KEY).",
            }
        try:
            _validate_odoo_url(str(cfg["url"]), has_api_key=bool(cfg["api_key"]))
        except ValueError as exc:
            return {
                "source": "odoo19",
                "mode": "solo_lectura",
                "status": "url_insegura",
                "connected": False,
                "configured": False,
                "data_enabled": False,
                "readonly_only": True,
                "allowed_methods": sorted(ALLOWED_READONLY_ORM_METHODS),
                "db_name": cfg["db"],
                "message": str(exc),
            }
        with self._lock:
            has_uid = self._uid is not None
        data_enabled = bool(cfg["data_enabled"])
        status_label = "conectado" if has_uid else "listo"
        msg = (
            f"BD {cfg['db']} · conexión solo lectura activa."
            if data_enabled
            else f"BD {cfg['db']} · conexión configurada en solo lectura (información deshabilitada)."
        )
        return {
            "source": "odoo19",
            "mode": "solo_lectura",
            "status": status_label,
            "connected": has_uid,
            "configured": True,
            "data_enabled": data_enabled,
            "readonly_only": True,
            "allowed_methods": sorted(ALLOWED_READONLY_ORM_METHODS),
            "db_name": cfg["db"],
            "message": msg,
        }

    def test_connection(self, timeout: float = 15.0) -> Dict[str, Any]:
        """Prueba únicamente versión y autenticación (sin leer ni modificar datos de negocio)."""
        cfg = self._get_config()
        if not self.is_configured():
            return self.get_status()
        ver = self._jsonrpc("common", "version", [], timeout=timeout)
        uid = self.authenticate()
        return {
            "source": "odoo19",
            "mode": "solo_lectura",
            "status": "conectado",
            "connected": True,
            "configured": True,
            "data_enabled": bool(cfg["data_enabled"]),
            "readonly_only": True,
            "db_name": cfg["db"],
            "uid": uid,
            "server_version": (ver or {}).get("server_version") if isinstance(ver, dict) else str(ver or ""),
            "message": (
                f"BD {cfg['db']} · conexión verificada en solo lectura (información deshabilitada)."
                if not cfg["data_enabled"]
                else f"BD {cfg['db']} · conexión verificada en solo lectura."
            ),
        }

    def _jsonrpc(self, service: str, method: str, args: List[Any], timeout: float = 20.0) -> Any:
        cfg = self._get_config()
        if not all(bool(cfg[k]) for k in ("url", "db", "user", "api_key")):
            raise RuntimeError("Odoo 19 sin credenciales configuradas.")
        safe_url = _validate_odoo_url(str(cfg["url"]), has_api_key=bool(cfg["api_key"]))
        with self._lock:
            self._req_id += 1
            req_id = self._req_id
        payload = {
            "jsonrpc": "2.0",
            "method": "call",
            "params": {"service": service, "method": method, "args": args},
            "id": req_id,
        }
        resp = requests.post(f"{safe_url}/jsonrpc", json=payload, timeout=timeout)
        resp.raise_for_status()
        body = resp.json()
        if "error" in body:
            err_msg = body["error"].get("data", {}).get("message") or body["error"].get("message") or "Error JSON-RPC"
            raise RuntimeError(f"Odoo solo lectura error: {err_msg}")
        return body.get("result")

    def authenticate(self) -> int:
        cfg = self._get_config()
        uid = self._jsonrpc("common", "authenticate", [cfg["db"], cfg["user"], cfg["api_key"], {}])
        if not uid:
            raise RuntimeError("Autenticación de solo lectura fallida en Odoo 19.")
        with self._lock:
            self._uid = int(uid)
            return self._uid

    def execute_readonly(
        self,
        model: str,
        method: str,
        args: Optional[List[Any]] = None,
        kwargs: Optional[Dict[str, Any]] = None,
    ) -> Any:
        """Ejecuta exclusivamente `search_read`, `fields_get` o `search_count` en Odoo 19."""
        if method not in ALLOWED_READONLY_ORM_METHODS:
            raise PermissionError(
                f"Operación bloqueada: el conector Odoo es 100% SOLO LECTURA (método '{method}' prohibido)."
            )
        cfg = self._get_config()
        with self._lock:
            uid = self._uid
        if uid is None:
            uid = self.authenticate()
        return self._jsonrpc(
            "object",
            "execute_kw",
            [cfg["db"], uid, cfg["api_key"], model, method, args or [], kwargs or {}],
        )

    def search_read(
        self,
        model: str,
        domain: Optional[List[Any]] = None,
        fields: Optional[List[str]] = None,
        limit: int = 5000,
        offset: int = 0,
        page_size: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        clean_offset = max(0, int(offset))
        clean_fields = fields or []
        clean_domain = domain or []
        if page_size is None and limit > 0:
            kw: Dict[str, Any] = {"fields": clean_fields, "limit": int(limit), "offset": clean_offset}
            return self.execute_readonly(model, "search_read", args=[clean_domain], kwargs=kw)

        chunk = max(1, int(page_size or 2000))
        max_total = int(limit) if limit > 0 else 100000
        collected: List[Dict[str, Any]] = []
        cur_offset = clean_offset
        while len(collected) < max_total:
            fetch_n = min(chunk, max_total - len(collected))
            batch = self.execute_readonly(
                model,
                "search_read",
                args=[clean_domain],
                kwargs={"fields": clean_fields, "limit": fetch_n, "offset": cur_offset},
            )
            if not isinstance(batch, list) or not batch:
                break
            collected.extend(batch)
            if len(batch) < fetch_n:
                break
            cur_offset += len(batch)
        return collected

    def fields_get(self, model: str) -> Dict[str, Any]:
        return self.execute_readonly(model, "fields_get", args=[], kwargs={"attributes": ["string", "type"]})

    def fetch_readonly_snapshot(self) -> Dict[str, Any]:
        """Si Odoo 19 está configurado y `ODOO_DATA_ENABLED=1`, extrae catálogo en solo lectura.
        Si `ODOO_DATA_ENABLED=0` (por defecto), solo verifica la conexión sin cargar ni habilitar información."""
        if not self.is_configured():
            return {
                "status": "sin_credenciales",
                "connected": False,
                "data_enabled": False,
                "products": [],
                "sales_lines": [],
            }
        if not self.is_data_enabled():
            conn_info = self.test_connection()
            return {
                "status": conn_info.get("status", "conectado"),
                "connected": bool(conn_info.get("connected")),
                "data_enabled": False,
                "server_version": conn_info.get("server_version"),
                "products": [],
                "sales_lines": [],
            }
        products = self.search_read(
            "product.product",
            domain=[["active", "=", True]],
            fields=["default_code", "name", "list_price", "standard_price", "volume", "categ_id"],
            limit=50000,
            offset=0,
            page_size=2000,
        )
        return {
            "status": "conectado",
            "connected": True,
            "data_enabled": True,
            "products": products,
            "sales_lines": [],
        }


_DEFAULT_ODOO_RO = OdooReadOnlyClient()


def get_odoo_readonly_client() -> OdooReadOnlyClient:
    return _DEFAULT_ODOO_RO
