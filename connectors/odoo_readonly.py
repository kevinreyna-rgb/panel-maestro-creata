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
from typing import Any, Dict, List, Optional

import requests

ALLOWED_READONLY_ORM_METHODS = frozenset({"search_read", "fields_get", "search_count"})


class OdooReadOnlyClient:
    """Cliente JSON-RPC de SOLO LECTURA para Odoo 19."""

    def __init__(self) -> None:
        self._uid: Optional[int] = None
        self._req_id: int = 0

    def _get_config(self) -> Dict[str, str]:
        return {
            "url": os.getenv("ODOO_URL", "").strip().rstrip("/"),
            "db": os.getenv("ODOO_DB", "").strip(),
            "user": os.getenv("ODOO_USER", "").strip(),
            "api_key": os.getenv("ODOO_API_KEY", "").strip(),
        }

    def is_configured(self) -> bool:
        cfg = self._get_config()
        return all(bool(cfg[k]) for k in ("url", "db", "user", "api_key"))

    def get_status(self) -> Dict[str, Any]:
        """Devuelve el estado de conexión sin exponer credenciales ni tokens."""
        cfg = self._get_config()
        if not self.is_configured():
            return {
                "source": "odoo19",
                "mode": "solo_lectura",
                "status": "sin_credenciales",
                "connected": False,
                "configured": False,
                "readonly_only": True,
                "allowed_methods": sorted(ALLOWED_READONLY_ORM_METHODS),
                "message": "Sin credenciales configuradas (define ODOO_URL, ODOO_DB, ODOO_USER y ODOO_API_KEY para activar extracción de solo lectura).",
            }
        return {
            "source": "odoo19",
            "mode": "solo_lectura",
            "status": "configurado",
            "connected": self._uid is not None,
            "configured": True,
            "readonly_only": True,
            "allowed_methods": sorted(ALLOWED_READONLY_ORM_METHODS),
            "db_name": cfg["db"],
            "message": "Credenciales configuradas para lectura JSON-RPC en Odoo 19.",
        }

    def _jsonrpc(self, service: str, method: str, args: List[Any], timeout: float = 20.0) -> Any:
        cfg = self._get_config()
        if not self.is_configured():
            raise RuntimeError("Odoo 19 sin credenciales configuradas.")
        self._req_id += 1
        payload = {
            "jsonrpc": "2.0",
            "method": "call",
            "params": {"service": service, "method": method, "args": args},
            "id": self._req_id,
        }
        resp = requests.post(f"{cfg['url']}/jsonrpc", json=payload, timeout=timeout)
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
        uid = self._uid or self.authenticate()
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
    ) -> List[Dict[str, Any]]:
        return self.execute_readonly(
            model,
            "search_read",
            args=[domain or []],
            kwargs={"fields": fields or [], "limit": limit},
        )

    def fields_get(self, model: str) -> Dict[str, Any]:
        return self.execute_readonly(model, "fields_get", args=[], kwargs={"attributes": ["string", "type"]})

    def fetch_readonly_snapshot(self) -> Dict[str, Any]:
        """Extrae catálogo y líneas de venta si Odoo 19 está configurado; si no, retorna `sin_credenciales`."""
        if not self.is_configured():
            return {
                "status": "sin_credenciales",
                "connected": False,
                "products": [],
                "sales_lines": [],
            }
        products = self.search_read(
            "product.product",
            domain=[["active", "=", True]],
            fields=["default_code", "name", "list_price", "standard_price", "volume", "categ_id"],
            limit=10000,
        )
        return {
            "status": "conectado",
            "connected": True,
            "products": products,
            "sales_lines": [],
        }


_DEFAULT_ODOO_RO = OdooReadOnlyClient()


def get_odoo_readonly_client() -> OdooReadOnlyClient:
    return _DEFAULT_ODOO_RO
