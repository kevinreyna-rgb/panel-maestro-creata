"""Conectores externos del Panel Maestro CREATA (escrituras en sandbox local; extracciones 100% solo lectura)."""

from connectors.live_sync import get_connections_status, sync_all_sources
from connectors.lppt_readonly import LPPTReadOnlyClient, get_lppt_client
from connectors.odoo_adapter import OdooAdapter, get_odoo_adapter
from connectors.odoo_readonly import OdooReadOnlyClient, get_odoo_readonly_client
from connectors.smuebleria_readonly import SMuebleriaReadOnlyClient, get_smuebleria_client
from connectors.users_sheet_readonly import UsersSheetReadOnlyClient, sync_users_from_sheet

__all__ = [
    "OdooAdapter",
    "get_odoo_adapter",
    "SMuebleriaReadOnlyClient",
    "get_smuebleria_client",
    "LPPTReadOnlyClient",
    "get_lppt_client",
    "OdooReadOnlyClient",
    "get_odoo_readonly_client",
    "UsersSheetReadOnlyClient",
    "sync_users_from_sheet",
    "sync_all_sources",
    "get_connections_status",
]
