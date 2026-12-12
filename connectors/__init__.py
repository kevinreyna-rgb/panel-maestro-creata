"""Conectores externos del Panel Maestro CREATA (escrituras en sandbox local; extracciones 100% solo lectura)."""

from connectors.live_sync import (
    enrich_existing_products_from_mcp,
    get_connections_status,
    sync_all_sources,
)
from connectors.lppt_readonly import LPPTReadOnlyClient, get_lppt_client
from connectors.mcp_repositorio_readonly import (
    ALLOWED_MCP_READONLY,
    MCPRepositorioReadOnlyClient,
    fetch_mcp_catalog,
    get_mcp_repositorio_client,
    get_mcp_status,
)
from connectors.odoo_adapter import OdooAdapter, get_odoo_adapter
from connectors.odoo_readonly import OdooReadOnlyClient, get_odoo_readonly_client
from connectors.paso2_readonly import (
    ALLOWED_PASO2_READONLY,
    compute_paso2_sale_line_metrics,
    load_paso2_all,
    load_sales_from_paso2,
    load_suppliers_from_paso2_xlsx,
)
from connectors.smuebleria_readonly import SMuebleriaReadOnlyClient, get_smuebleria_client
from connectors.users_sheet_readonly import UsersSheetReadOnlyClient, sync_users_from_sheet

__all__ = [
    "OdooAdapter",
    "get_odoo_adapter",
    "SMuebleriaReadOnlyClient",
    "get_smuebleria_client",
    "LPPTReadOnlyClient",
    "get_lppt_client",
    "ALLOWED_MCP_READONLY",
    "MCPRepositorioReadOnlyClient",
    "get_mcp_repositorio_client",
    "fetch_mcp_catalog",
    "get_mcp_status",
    "ALLOWED_PASO2_READONLY",
    "compute_paso2_sale_line_metrics",
    "load_suppliers_from_paso2_xlsx",
    "load_sales_from_paso2",
    "load_paso2_all",
    "OdooReadOnlyClient",
    "get_odoo_readonly_client",
    "UsersSheetReadOnlyClient",
    "sync_users_from_sheet",
    "sync_all_sources",
    "enrich_existing_products_from_mcp",
    "get_connections_status",
]
