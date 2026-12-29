"""Capa de base de datos SQLite para el Panel Maestro CREATA.

Incluye:
- Esquema completo alineado a Prompt Maestro (Sec. 5, 6, 15, 16, 17, 19).
- Triggers inalterables en `audit_log` (BEFORE UPDATE y BEFORE DELETE).
- Helpers de conexión, transacciones y acceso jerárquico a parámetros (Regla 17.11).
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DEFAULT_DB_PATH = Path(os.environ.get("PANEL_MAESTRO_DB_PATH", str(DATA_DIR / "panel_maestro.db")))

# Estados de OC que cuentan como comprometidas / por llegar (incluye borrador para evitar doble compra)
COMMITTED_PO_STATUSES = ("draft", "open", "partial")
COMMITTED_PO_STATUSES_SQL = "('draft', 'open', 'partial')"

_THREAD_LOCAL = threading.local()
_TEMP_DIR_PREFIX = os.path.normcase(os.path.realpath(tempfile.gettempdir()))


class _PooledConnection:
    """Envoltorio ligero sobre una conexión SQLite reutilizada por hilo.

    Evita reabrir el archivo en Google DriveFS en cada request HTTP y mantiene
    caliente la caché de páginas en RAM (`PRAGMA cache_size = -32768`).
    Al llamar `.close()` hace rollback si quedó una transacción abierta sin cerrar
    el descriptor subyacente.
    """

    __slots__ = ("_conn", "_closed")

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._closed = False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
        except sqlite3.Error:
            pass

    def __enter__(self) -> "_PooledConnection":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if exc_type is not None:
            try:
                self._conn.rollback()
            except sqlite3.Error:
                pass
        else:
            try:
                self._conn.commit()
            except sqlite3.Error:
                pass
        self.close()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


def _is_temp_db_path(path: Path) -> bool:
    norm = os.path.normcase(os.path.realpath(str(path)))
    return norm.startswith(_TEMP_DIR_PREFIX)


def _configure_connection_pragmas(conn: sqlite3.Connection) -> None:
    """Aplica PRAGMAs seguros para unidades locales y Google DriveFS (sin WAL ni mmap)."""
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA busy_timeout = 30000;")
    for pragma in (
        "PRAGMA temp_store = MEMORY;",
        "PRAGMA cache_size = -32768;",
        "PRAGMA mmap_size = 0;",
        "PRAGMA synchronous = NORMAL;",
    ):
        try:
            conn.execute(pragma)
        except sqlite3.OperationalError:
            pass


def _open_raw_connection(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    _configure_connection_pragmas(conn)
    return conn


def close_pooled_connections() -> None:
    """Cierra las conexiones reutilizadas en el hilo actual (útil en apagado limpio)."""
    pool: Optional[Dict[str, sqlite3.Connection]] = getattr(_THREAD_LOCAL, "conns", None)
    if not pool:
        return
    for raw in list(pool.values()):
        try:
            raw.close()
        except sqlite3.Error:
            pass
    pool.clear()


def now_iso() -> str:
    """Marca de tiempo UTC ISO-8601 sin microsegundos."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def today_iso() -> str:
    """Fecha actual YYYY-MM-DD (configurable vía env para pruebas reproducibles)."""
    override = os.environ.get("PANEL_MAESTRO_TODAY")
    if override:
        return override.strip()
    return datetime.now().strftime("%Y-%m-%d")


def get_db_path(db_path: Optional[str | Path] = None) -> Path:
    path = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def get_connection(db_path: Optional[str | Path] = None, *, reuse: bool = True) -> sqlite3.Connection:
    """Abre o reutiliza una conexión SQLite segura en unidades locales y Google DriveFS.

    Reutiliza la conexión por hilo únicamente para bases de datos persistentes (nunca
    en directorios temporales, para evitar bloqueos de borrado en Windows).
    """
    path = get_db_path(db_path)
    if not reuse or _is_temp_db_path(path):
        return _open_raw_connection(path)

    key = os.path.normcase(os.path.realpath(str(path)))
    pool: Dict[str, sqlite3.Connection] = getattr(_THREAD_LOCAL, "conns", None)
    if pool is None:
        pool = {}
        _THREAD_LOCAL.conns = pool

    raw = pool.get(key)
    if raw is not None:
        try:
            # Verificación rápida sin I/O de disco si la conexión sigue sana
            raw.in_transaction
            return _PooledConnection(raw)  # type: ignore[return-value]
        except sqlite3.Error:
            try:
                raw.close()
            except sqlite3.Error:
                pass
            pool.pop(key, None)

    raw = _open_raw_connection(path)
    pool[key] = raw
    return _PooledConnection(raw)  # type: ignore[return-value]


@contextmanager
def transaction(conn: Optional[sqlite3.Connection] = None, db_path: Optional[str | Path] = None):
    """Context manager transaccional seguro (commit o rollback)."""
    owns_conn = conn is None
    active_conn = conn if conn is not None else get_connection(db_path)
    try:
        yield active_conn
        active_conn.commit()
    except Exception:
        active_conn.rollback()
        raise
    finally:
        if owns_conn:
            active_conn.close()


def row_to_dict(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    return dict(row)


def rows_to_dicts(rows: Iterable[sqlite3.Row]) -> List[Dict[str, Any]]:
    return [dict(r) for r in rows]


SCHEMA_SQL = """
-- 1. Tiendas (Formato + Ciudad único cuando activa)
CREATE TABLE IF NOT EXISTS stores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL UNIQUE,
    format TEXT NOT NULL CHECK (format IN ('Creata', 'Living', 'Casa')),
    city TEXT NOT NULL,
    opened_date TEXT,
    reference_store_id INTEGER REFERENCES stores(id),
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_stores_format_city_active
    ON stores(format, city) WHERE active = 1;

-- 2. Ubicaciones de inventario
CREATE TABLE IF NOT EXISTS locations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    location_type TEXT NOT NULL CHECK (
        location_type IN (
            'cedis', 'cedis_revision', 'store_floor', 'store_warehouse',
            'rezagados', 'reparaciones', 'outlet',
            'incompletos', 'garantias', 'mermas', 'consignas'
        )
    ),
    store_id INTEGER REFERENCES stores(id),
    is_sellable INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1
);

-- 3. Capacidad de exhibición por tienda y categoría (piezas)
CREATE TABLE IF NOT EXISTS store_capacities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    store_id INTEGER NOT NULL REFERENCES stores(id),
    category TEXT NOT NULL,
    capacity_pieces INTEGER NOT NULL DEFAULT 0,
    updated_by TEXT,
    updated_at TEXT NOT NULL,
    validated_by TEXT,
    validated_at TEXT,
    UNIQUE(store_id, category)
);

-- 4. Subcategorías de Top (tabla propia y editable)
CREATE TABLE IF NOT EXISTS top_subcategories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    category TEXT NOT NULL,
    top_size INTEGER NOT NULL DEFAULT 4 CHECK (top_size BETWEEN 2 AND 8),
    auto_proposed_size INTEGER NOT NULL DEFAULT 4,
    median_sales_12m REAL,
    median_margin_12m REAL,
    updated_at TEXT NOT NULL
);

-- 5. Catálogo controlado de características de producto (administra gerente comercial)
CREATE TABLE IF NOT EXISTS characteristics_catalog (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    created_by TEXT,
    created_at TEXT NOT NULL
);

-- 6. Proveedores (soporta Paso 2: 69 proveedores reales, condiciones Pendiente con NULL y sin datos bancarios)
CREATE TABLE IF NOT EXISTS suppliers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL UNIQUE,
    sales_system_name TEXT,
    legal_name TEXT,
    contact_name TEXT,
    rfc TEXT,
    email TEXT,
    phone TEXT,
    supplier_type TEXT NOT NULL DEFAULT 'Producto'
        CHECK (supplier_type IN ('Producto', 'Servicio')),
    origin TEXT CHECK (origin IS NULL OR origin IN ('nacional', 'importado')),
    currency TEXT CHECK (currency IS NULL OR currency IN ('MXN', 'USD')),
    freight_days INTEGER,
    freight_pct REAL,
    freight_certified INTEGER NOT NULL DEFAULT 0,
    payment_advance_pct REAL,
    payment_delivery_pct REAL,
    payment_credit_pct REAL,
    credit_days INTEGER,
    payment_trigger_event TEXT
        CHECK (
            payment_trigger_event IS NULL OR payment_trigger_event IN (
                'orden', 'embarque', 'recepcion', 'factura', 'produccion_terminada', 'dia_28_mes'
            )
        ),
    credit_event_label TEXT,
    production_days_backup INTEGER,
    measured_lead_time_days REAL,
    container_cbm_capacity REAL NOT NULL DEFAULT 68.0,
    certified_fields_json TEXT NOT NULL DEFAULT '{}',
    conditions_status TEXT NOT NULL DEFAULT 'OK'
        CHECK (conditions_status IN ('OK', 'Pendiente')),
    notes TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    CHECK (
        conditions_status = 'Pendiente'
        OR (payment_advance_pct IS NULL AND payment_delivery_pct IS NULL AND payment_credit_pct IS NULL)
        OR (
            payment_advance_pct IS NOT NULL
            AND payment_delivery_pct IS NOT NULL
            AND payment_credit_pct IS NOT NULL
            AND ROUND(payment_advance_pct + payment_delivery_pct + payment_credit_pct, 2) = 100.0
        )
    )
);

-- 7. Usuarios y roles estrictos
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    full_name TEXT NOT NULL,
    email TEXT NOT NULL DEFAULT '',
    alt_email TEXT,
    role TEXT NOT NULL CHECK (
        role IN (
            'direccion', 'compras', 'gerente_comercial',
            'gerente_tienda', 'almacen', 'administrador', 'asesor_ventas'
        )
    ),
    store_id INTEGER REFERENCES stores(id),
    password_hash TEXT NOT NULL,
    must_change_password INTEGER NOT NULL DEFAULT 0,
    custom_permissions_json TEXT NOT NULL DEFAULT '{}',
    session_version INTEGER NOT NULL DEFAULT 1,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

-- 8. Suplentes de aprobación con vigencia de fechas
CREATE TABLE IF NOT EXISTS approval_delegates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    delegator_user_id INTEGER NOT NULL REFERENCES users(id),
    delegate_user_id INTEGER NOT NULL REFERENCES users(id),
    scope_role TEXT NOT NULL CHECK (scope_role IN ('direccion', 'gerente_comercial')),
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    reason TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- 9. Productos (clave = unidad mínima)
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sku TEXT NOT NULL UNIQUE,
    supplier_sku TEXT,
    photo_key TEXT,
    name TEXT NOT NULL,
    dimensions TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL,
    catalog_subcategory TEXT NOT NULL DEFAULT '',
    top_subcategory_id INTEGER REFERENCES top_subcategories(id),
    model_name TEXT NOT NULL,
    collection_name TEXT NOT NULL DEFAULT '',
    supplier_id INTEGER NOT NULL REFERENCES suppliers(id),
    cost REAL NOT NULL DEFAULT 0.0,
    list_price REAL NOT NULL DEFAULT 0.0,
    cbm REAL,
    production_days INTEGER,
    min_order_qty INTEGER NOT NULL DEFAULT 1,
    order_multiple INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'Candidato' CHECK (
        status IN (
            'Candidato', 'Prueba', 'Maestra', 'Complemento',
            'Bajo pedido', 'Rezagado', 'Outlet', 'Sustituto', 'Baja', 'Sin definir'
        )
    ),
    creata_category TEXT CHECK (
        creata_category IS NULL OR creata_category IN (
            'TOP', 'EXMAE', 'LINE', 'NEW', 'DESCON',
            'SPEC', 'PROJECT', 'SERV', 'TALLER', 'ARCHIVADO'
        )
    ),
    proposed_category TEXT CHECK (
        proposed_category IS NULL OR proposed_category IN (
            'TOP', 'EXMAE', 'LINE', 'NEW', 'DESCON',
            'SPEC', 'PROJECT', 'SERV', 'TALLER', 'ARCHIVADO'
        )
    ),
    proposed_category_reason TEXT NOT NULL DEFAULT '',
    proposed_category_at TEXT,
    proposed_category_status TEXT NOT NULL DEFAULT '' CHECK (
        proposed_category_status IN (
            '', 'pendiente_comercial', 'pendiente_direccion', 'aprobada', 'rechazada'
        )
    ),
    proposed_category_rejected_month TEXT,
    category_pinned INTEGER NOT NULL DEFAULT 0,
    category_pin_reason TEXT NOT NULL DEFAULT '',
    category_review_date TEXT,
    base_product_id INTEGER REFERENCES products(id),
    category_last_changed_at TEXT,
    supplier_discontinued INTEGER NOT NULL DEFAULT 0,
    kit_component TEXT,
    kit_size TEXT,
    allowed_formats_json TEXT NOT NULL DEFAULT '["Creata"]',
    allowed_cities_json TEXT NOT NULL DEFAULT '["Todas"]',
    is_top_manual INTEGER,
    replaces_product_id INTEGER REFERENCES products(id),
    characteristics_json TEXT NOT NULL DEFAULT '[]',
    set_number TEXT,
    set_role TEXT,
    set_qty_per_set INTEGER NOT NULL DEFAULT 1,
    is_modular INTEGER NOT NULL DEFAULT 0,
    modular_typical_config_json TEXT,
    simplified_min_qty INTEGER,
    simplified_max_qty INTEGER,
    created_at TEXT NOT NULL,
    first_exhibition_date TEXT,
    trial_start_date TEXT,
    rezagado_start_date TEXT,
    baja_date TEXT,
    baja_closing_note TEXT,
    current_discount_pct REAL NOT NULL DEFAULT 20.0,
    pre_overstock_discount_pct REAL,
    rezagado_clock_paused INTEGER NOT NULL DEFAULT 0,
    rezagado_clock_offset_days INTEGER NOT NULL DEFAULT 0,
    manual_order_qty REAL,
    manual_order_qty_by TEXT,
    manual_order_qty_at TEXT,
    manual_order_reason TEXT,
    manual_discount_pct REAL,
    manual_discount_by TEXT,
    manual_discount_at TEXT,
    manual_discount_reason TEXT,
    onboarding_approved INTEGER NOT NULL DEFAULT 1,
    onboarding_approved_by TEXT,
    onboarding_approved_at TEXT,
    certified_fields_json TEXT NOT NULL DEFAULT '{}',
    previous_performance_label TEXT,
    odoo_synced_at TEXT,
    first_received_date TEXT,
    last_floor_exit_date TEXT,
    unexhibited_since_boot INTEGER NOT NULL DEFAULT 0,
    floor_boot_date TEXT,
    archived INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS ix_products_category ON products(category);
CREATE INDEX IF NOT EXISTS ix_products_model ON products(model_name);
CREATE INDEX IF NOT EXISTS ix_products_status ON products(status);
CREATE INDEX IF NOT EXISTS ix_products_supplier ON products(supplier_id);
CREATE INDEX IF NOT EXISTS ix_products_set ON products(set_number);

-- 10. Membresía múltiple en sets (una pieza puede pertenecer a más de un set)
CREATE TABLE IF NOT EXISTS product_set_memberships (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    set_number TEXT NOT NULL,
    product_id INTEGER NOT NULL REFERENCES products(id),
    role TEXT NOT NULL DEFAULT '',
    qty_per_set INTEGER NOT NULL DEFAULT 1,
    UNIQUE(set_number, product_id)
);

-- 11. Excepciones de exhibición por producto y tienda
CREATE TABLE IF NOT EXISTS product_store_exceptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id),
    store_id INTEGER NOT NULL REFERENCES stores(id),
    exception_type TEXT NOT NULL CHECK (exception_type IN ('include', 'exclude')),
    reason TEXT NOT NULL,
    created_by TEXT NOT NULL,
    expires_at TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

-- 12. Saldos de inventario por producto y ubicación
CREATE TABLE IF NOT EXISTS inventory_balances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id),
    location_id INTEGER NOT NULL REFERENCES locations(id),
    qty_physical REAL NOT NULL DEFAULT 0.0,
    qty_reserved REAL NOT NULL DEFAULT 0.0,
    updated_at TEXT NOT NULL,
    UNIQUE(product_id, location_id)
);

CREATE INDEX IF NOT EXISTS ix_inv_product ON inventory_balances(product_id);

-- 13. Órdenes de compra (abiertas e históricas)
CREATE TABLE IF NOT EXISTS purchase_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    po_number TEXT NOT NULL UNIQUE,
    supplier_id INTEGER NOT NULL REFERENCES suppliers(id),
    order_date TEXT NOT NULL,
    original_promised_date TEXT NOT NULL,
    current_promised_date TEXT NOT NULL,
    received_date TEXT,
    status TEXT NOT NULL DEFAULT 'open'
        CHECK (status IN ('draft', 'open', 'partial', 'received', 'cancelled')),
    is_for_customer_order INTEGER NOT NULL DEFAULT 0,
    odoo_rfq_ref TEXT,
    po_origin_env TEXT NOT NULL DEFAULT 'sandbox',
    cut_window_until TEXT,
    confirmed_at TEXT,
    session_id INTEGER,
    category TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT 'sistema',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS purchase_order_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    po_id INTEGER NOT NULL REFERENCES purchase_orders(id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    qty_ordered REAL NOT NULL,
    qty_received REAL NOT NULL DEFAULT 0.0,
    unit_cost REAL NOT NULL,
    for_exhibition INTEGER NOT NULL DEFAULT 0,
    target_store_id INTEGER REFERENCES stores(id),
    replaces_exhibition_product_id INTEGER REFERENCES products(id),
    is_for_customer_order INTEGER NOT NULL DEFAULT 0,
    line_status TEXT NOT NULL DEFAULT 'open'
        CHECK (line_status IN ('open', 'partial', 'received', 'cancelled'))
);

CREATE INDEX IF NOT EXISTS ix_pol_product ON purchase_order_lines(product_id);
CREATE INDEX IF NOT EXISTS ix_pol_po ON purchase_order_lines(po_id);

CREATE TABLE IF NOT EXISTS purchase_order_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    po_id INTEGER NOT NULL REFERENCES purchase_orders(id),
    event_type TEXT NOT NULL CHECK (
        event_type IN ('created', 'date_change', 'contact_comment', 'cancel', 'request_date', 'merged', 'confirmed')
    ),
    old_promised_date TEXT,
    new_promised_date TEXT,
    comment TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- 14. Picos de venta
CREATE TABLE IF NOT EXISTS sales_peaks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER REFERENCES products(id),
    model_name TEXT NOT NULL DEFAULT '',
    folio TEXT NOT NULL DEFAULT '',
    period_ym TEXT NOT NULL,
    detection_type TEXT NOT NULL CHECK (
        detection_type IN ('folio_monto', 'folio_piezas', 'mes_atipico')
    ),
    magnitude_units REAL NOT NULL DEFAULT 0.0,
    magnitude_amount REAL NOT NULL DEFAULT 0.0,
    classification TEXT NOT NULL DEFAULT 'Sin clasificar' CHECK (
        classification IN ('Sin clasificar', 'Proyecto', 'Promoción', 'Tendencia', 'Atípico')
    ),
    classified_by TEXT,
    classified_at TEXT,
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

-- 15. Ventas históricas y recientes (soporta Paso 2: descuento por partida, sucursales válidas sin tienda física, 0 PII de clientes)
CREATE TABLE IF NOT EXISTS sales_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sale_date TEXT NOT NULL,
    folio TEXT NOT NULL,
    product_id INTEGER NOT NULL REFERENCES products(id),
    sku TEXT NOT NULL,
    store_id INTEGER REFERENCES stores(id),
    units REAL NOT NULL,
    net_price_unit REAL NOT NULL,
    list_price_unit REAL NOT NULL,
    discount_pct REAL NOT NULL DEFAULT 0.0,
    discount_estimated INTEGER NOT NULL DEFAULT 0,
    discount_amount_unit REAL,
    discount_valid INTEGER NOT NULL DEFAULT 1,
    margin_valid INTEGER NOT NULL DEFAULT 1,
    sold_below_cost INTEGER NOT NULL DEFAULT 0,
    unit_cost REAL NOT NULL DEFAULT 0.0,
    line_total_price REAL,
    line_total_cost REAL,
    order_status TEXT,
    order_type TEXT,
    branch_name TEXT,
    delivery_date TEXT,
    price_includes_iva INTEGER NOT NULL DEFAULT 1,
    channel TEXT NOT NULL DEFAULT 'Tienda' CHECK (channel IN ('Tienda', 'Proyecto')),
    is_special_order INTEGER NOT NULL DEFAULT 0,
    is_return INTEGER NOT NULL DEFAULT 0,
    peak_id INTEGER REFERENCES sales_peaks(id),
    source TEXT NOT NULL DEFAULT 'historico'
);

CREATE INDEX IF NOT EXISTS ix_sales_product_date ON sales_history(product_id, sale_date);
CREATE INDEX IF NOT EXISTS ix_sales_folio ON sales_history(folio);
CREATE INDEX IF NOT EXISTS ix_sales_store_date ON sales_history(store_id, sale_date);

-- 16. Foto diaria (existencia física, apartada y descuento vigente por día)
CREATE TABLE IF NOT EXISTS daily_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_date TEXT NOT NULL,
    product_id INTEGER NOT NULL REFERENCES products(id),
    location_id INTEGER NOT NULL REFERENCES locations(id),
    qty_physical REAL NOT NULL DEFAULT 0.0,
    qty_reserved REAL NOT NULL DEFAULT 0.0,
    discount_pct REAL NOT NULL DEFAULT 20.0,
    UNIQUE(snapshot_date, product_id, location_id)
);

CREATE INDEX IF NOT EXISTS ix_snapshots_prod_date ON daily_snapshots(product_id, snapshot_date);
CREATE INDEX IF NOT EXISTS ix_snapshots_date ON daily_snapshots(snapshot_date);

-- 17. Notificaciones de producto sin stock (gerentes de tienda)
CREATE TABLE IF NOT EXISTS stockout_notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id),
    store_id INTEGER NOT NULL REFERENCES stores(id),
    qty_requested INTEGER NOT NULL DEFAULT 1,
    customer_note TEXT NOT NULL DEFAULT '',
    reported_by TEXT NOT NULL,
    resolved INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

-- 18. Parámetros configurables con jerarquía (Regla 17.11)
CREATE TABLE IF NOT EXISTS parameters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    param_key TEXT NOT NULL,
    scope_type TEXT NOT NULL DEFAULT 'global'
        CHECK (scope_type IN ('global', 'category', 'top_subcategory', 'supplier')),
    scope_value TEXT NOT NULL DEFAULT '*',
    value_text TEXT NOT NULL,
    value_type TEXT NOT NULL DEFAULT 'float'
        CHECK (value_type IN ('int', 'float', 'bool', 'str', 'json')),
    label TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    unit TEXT NOT NULL DEFAULT '',
    editable_by TEXT NOT NULL DEFAULT 'direccion',
    updated_by TEXT NOT NULL DEFAULT 'sistema',
    updated_at TEXT NOT NULL,
    UNIQUE(param_key, scope_type, scope_value)
);

-- 19. Pedidos propuestos (flujo 10.1 + Complemento Sesión de Compra)
CREATE TABLE IF NOT EXISTS order_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_name TEXT NOT NULL,
    category TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'borrador'
        CHECK (status IN ('borrador', 'enviado', 'devuelto', 'aprobado', 'parcial', 'rechazado', 'creado_en_odoo')),
    submitted_by TEXT,
    submitted_at TEXT,
    decided_by TEXT,
    decided_at TEXT,
    on_behalf_of TEXT,
    decision_reason TEXT NOT NULL DEFAULT '',
    total_cost_landed REAL NOT NULL DEFAULT 0.0,
    total_cbm REAL NOT NULL DEFAULT 0.0,
    out_of_budget_lines_count INTEGER NOT NULL DEFAULT 0,
    session_id INTEGER,
    merge_target_po_id INTEGER REFERENCES purchase_orders(id),
    return_comment TEXT NOT NULL DEFAULT '',
    returned_by TEXT,
    returned_at TEXT,
    budget_override_by TEXT,
    budget_override_reason TEXT NOT NULL DEFAULT '',
    idempotency_key TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS order_proposal_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_id INTEGER NOT NULL REFERENCES order_proposals(id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    supplier_id INTEGER NOT NULL REFERENCES suppliers(id),
    suggested_qty REAL NOT NULL DEFAULT 0.0,
    requested_qty REAL NOT NULL DEFAULT 0.0,
    approved_qty REAL,
    unit_cost REAL NOT NULL DEFAULT 0.0,
    unit_cost_with_iva REAL NOT NULL DEFAULT 0.0,
    iva_rate_applied REAL NOT NULL DEFAULT 0.16,
    landed_unit_cost REAL NOT NULL DEFAULT 0.0,
    cbm_total REAL NOT NULL DEFAULT 0.0,
    is_exhibition_line INTEGER NOT NULL DEFAULT 0,
    target_store_id INTEGER REFERENCES stores(id),
    exit_product_id INTEGER REFERENCES products(id),
    is_out_of_budget INTEGER NOT NULL DEFAULT 0,
    line_status TEXT NOT NULL DEFAULT 'pendiente'
        CHECK (line_status IN ('pendiente', 'aprobada', 'ajustada', 'rechazada', 'devuelta', 'creada_en_odoo')),
    line_reason TEXT NOT NULL DEFAULT '',
    edited_by TEXT,
    edited_at TEXT,
    session_line_id INTEGER,
    po_id INTEGER REFERENCES purchase_orders(id),
    po_line_id INTEGER REFERENCES purchase_order_lines(id),
    odoo_rfq_ref TEXT
);

-- 20. Lotes de descuentos (flujo 10.2)
CREATE TABLE IF NOT EXISTS discount_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    batch_type TEXT NOT NULL DEFAULT 'programada'
        CHECK (batch_type IN ('programada', 'dinamico', 'rezagado')),
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'borrador'
        CHECK (status IN ('borrador', 'programado', 'vigente', 'cancelado')),
    version INTEGER NOT NULL DEFAULT 1,
    created_by TEXT NOT NULL,
    approved_by TEXT,
    on_behalf_of TEXT,
    reason TEXT NOT NULL DEFAULT '',
    odoo_pricelist_ref TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS discount_batch_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL REFERENCES discount_batches(id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    old_discount_pct REAL NOT NULL,
    suggested_discount_pct REAL NOT NULL,
    new_discount_pct REAL NOT NULL,
    margin_after_pct REAL NOT NULL DEFAULT 0.0,
    reason TEXT NOT NULL DEFAULT '',
    line_status TEXT NOT NULL DEFAULT 'activo'
        CHECK (line_status IN ('activo', 'cancelado'))
);

-- 21. Solicitudes de intercambio de exhibición (flujo 10.3 + Complemento 15 dic Sec. 12 y 14)
CREATE TABLE IF NOT EXISTS exchange_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    store_id INTEGER NOT NULL REFERENCES stores(id),
    cut_date TEXT NOT NULL,
    cut_id INTEGER,
    status TEXT NOT NULL DEFAULT 'enviada'
        CHECK (status IN ('enviada', 'aprobada', 'programada', 'en_revision', 'realizada', 'rechazada')),
    created_by TEXT NOT NULL,
    approved_by TEXT,
    on_behalf_of TEXT,
    reason TEXT NOT NULL DEFAULT '',
    odoo_transfer_ref TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS exchange_request_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id INTEGER NOT NULL REFERENCES exchange_requests(id),
    direction TEXT NOT NULL CHECK (direction IN ('sale', 'entra')),
    product_id INTEGER NOT NULL REFERENCES products(id),
    qty INTEGER NOT NULL DEFAULT 1,
    from_location_id INTEGER REFERENCES locations(id),
    to_location_id INTEGER REFERENCES locations(id),
    paired_product_id INTEGER REFERENCES products(id),
    movement_kind TEXT NOT NULL DEFAULT '',
    set_group_key TEXT,
    is_approximate_set INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    line_status TEXT NOT NULL DEFAULT 'pendiente'
        CHECK (line_status IN ('pendiente', 'aprobada', 'en_revision', 'realizada', 'rechazada'))
);

-- 22. Apartados de lugar de exhibición (PM p. 27)
CREATE TABLE IF NOT EXISTS exhibition_reservations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    store_id INTEGER NOT NULL REFERENCES stores(id),
    category TEXT NOT NULL,
    enter_product_id INTEGER NOT NULL REFERENCES products(id),
    exit_product_id INTEGER REFERENCES products(id),
    proposal_line_id INTEGER REFERENCES order_proposal_lines(id),
    status TEXT NOT NULL DEFAULT 'apartado'
        CHECK (status IN ('apartado', 'trasladado', 'liberado')),
    created_at TEXT NOT NULL
);

-- 23. Comentarios y tareas
CREATE TABLE IF NOT EXISTS comments_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER REFERENCES products(id),
    po_id INTEGER REFERENCES purchase_orders(id),
    entry_type TEXT NOT NULL DEFAULT 'comentario' CHECK (entry_type IN ('comentario', 'tarea')),
    text TEXT NOT NULL,
    author_id INTEGER REFERENCES users(id),
    author_name TEXT NOT NULL,
    assignee_id INTEGER REFERENCES users(id),
    assignee_name TEXT,
    due_date TEXT,
    status TEXT NOT NULL DEFAULT 'abierta' CHECK (status IN ('abierta', 'en_proceso', 'cerrada')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 24. Calificación de utilidad de Análisis comercial
CREATE TABLE IF NOT EXISTS analysis_feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id),
    analysis_tag TEXT NOT NULL DEFAULT '',
    helpful INTEGER NOT NULL CHECK (helpful IN (0, 1)),
    comment TEXT NOT NULL DEFAULT '',
    user_id INTEGER REFERENCES users(id),
    username TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- 25. Vistas guardadas por rol y personales
CREATE TABLE IF NOT EXISTS saved_views (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    owner_user_id INTEGER REFERENCES users(id),
    role_scope TEXT,
    is_default INTEGER NOT NULL DEFAULT 0,
    config_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 26. Bitácora 100% inalterable
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER REFERENCES products(id),
    entity_type TEXT NOT NULL,
    entity_id INTEGER,
    field_name TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    user_id INTEGER REFERENCES users(id),
    username TEXT NOT NULL,
    user_role TEXT NOT NULL,
    on_behalf_of TEXT,
    reason TEXT NOT NULL DEFAULT '',
    batch_group_id TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_audit_product ON audit_log(product_id);
CREATE INDEX IF NOT EXISTS ix_audit_entity ON audit_log(entity_type, entity_id);
CREATE INDEX IF NOT EXISTS ix_audit_created ON audit_log(created_at);

CREATE TRIGGER IF NOT EXISTS trg_audit_log_no_update
BEFORE UPDATE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log es inalterable');
END;

CREATE TRIGGER IF NOT EXISTS trg_audit_log_no_delete
BEFORE DELETE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'audit_log es inalterable');
END;

-- 27. Evidencia local de escrituras simuladas en modo sandbox Odoo (D4)
CREATE TABLE IF NOT EXISTS sandbox_odoo_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_type TEXT NOT NULL,
    external_ref TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'sandbox_created',
    summary TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL,
    created_by TEXT NOT NULL,
    on_behalf_of TEXT,
    created_at TEXT NOT NULL
);

-- 28. Comunicados generados por eventos del sistema (PM Sec. 12)
CREATE TABLE IF NOT EXISTS communications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    comm_type TEXT NOT NULL,
    title TEXT NOT NULL,
    recipients_role TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    batch_id INTEGER REFERENCES discount_batches(id),
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- 29. Caché de cálculos del Panel Maestro (actualizada por engines/pipeline.py)
CREATE TABLE IF NOT EXISTS panel_cache (
    product_id INTEGER PRIMARY KEY REFERENCES products(id),
    computed_at TEXT NOT NULL,
    semaphore_overall TEXT NOT NULL DEFAULT 'gris',
    semaphore_availability TEXT NOT NULL DEFAULT 'gris',
    semaphore_excess TEXT NOT NULL DEFAULT 'gris',
    semaphore_exhibition TEXT NOT NULL DEFAULT 'gris',
    is_top INTEGER NOT NULL DEFAULT 0,
    performance_label TEXT NOT NULL DEFAULT 'Sin clasificar',
    rotation_label TEXT NOT NULL DEFAULT 'Normal',
    coverage_months REAL,
    suggested_order_qty REAL NOT NULL DEFAULT 0.0,
    suggested_discount_pct REAL NOT NULL DEFAULT 20.0,
    available_today REAL NOT NULL DEFAULT 0.0,
    on_the_way_inventory REAL NOT NULL DEFAULT 0.0,
    total_to_sell REAL NOT NULL DEFAULT 0.0,
    has_overdue_po INTEGER NOT NULL DEFAULT 0,
    has_overdue_po_90d INTEGER NOT NULL DEFAULT 0,
    out_of_budget INTEGER NOT NULL DEFAULT 0,
    alerts_count INTEGER NOT NULL DEFAULT 0,
    uncertified_count INTEGER NOT NULL DEFAULT 0,
    metrics_json TEXT NOT NULL DEFAULT '{}'
);

-- 30. Caché de presupuesto por categoría
CREATE TABLE IF NOT EXISTS budget_cache (
    category TEXT PRIMARY KEY,
    computed_at TEXT NOT NULL,
    data_json TEXT NOT NULL DEFAULT '{}'
);

-- 31. Historial de extracciones en solo lectura (SMueblería, LPPT, Fotos, Odoo)
CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ok',
    triggered_by TEXT NOT NULL DEFAULT 'sistema',
    summary_json TEXT NOT NULL DEFAULT '{}'
);

-- 32. Permisos configurables por rol (gestionados por Dirección y propietario técnico)
CREATE TABLE IF NOT EXISTS role_permissions (
    role TEXT PRIMARY KEY CHECK (
        role IN (
            'direccion', 'compras', 'gerente_comercial',
            'gerente_tienda', 'almacen', 'administrador', 'asesor_ventas'
        )
    ),
    spaces_json TEXT NOT NULL DEFAULT '[]',
    capabilities_json TEXT NOT NULL DEFAULT '{}',
    updated_by TEXT NOT NULL DEFAULT 'sistema',
    updated_at TEXT NOT NULL
);

-- 33. Historial de entradas/salidas de piso para "Días en almacén sin exhibirse" (Complemento 11 dic Sec. 2)
CREATE TABLE IF NOT EXISTS floor_display_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id),
    store_id INTEGER REFERENCES stores(id),
    event_type TEXT NOT NULL CHECK (
        event_type IN ('entrada_piso', 'salida_piso', 'recepcion_inicial', 'arranque_sin_historia')
    ),
    event_date TEXT NOT NULL,
    qty_after REAL NOT NULL DEFAULT 0.0,
    notes TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'sistema',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_floor_display_events_prod_date
    ON floor_display_events(product_id, event_date DESC);

-- 34. Antigüedad precalculada en exhibición por producto y tienda (Kárdex 2024 + eventos)
CREATE TABLE IF NOT EXISTS floor_tenure (
    product_id INTEGER NOT NULL REFERENCES products(id),
    store_id INTEGER NOT NULL REFERENCES stores(id),
    first_exhibition_date TEXT,
    current_streak_start_date TEXT,
    accumulated_floor_days INTEGER NOT NULL DEFAULT 0,
    last_exit_date TEXT,
    reentry_count INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'sistema',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (product_id, store_id)
);
CREATE INDEX IF NOT EXISTS ix_floor_tenure_prod ON floor_tenure(product_id);

-- 35. Capas / renglones de costo por inventario (Complemento 2 pág. 8: valuación por renglón; respaldo a products.cost)
CREATE TABLE IF NOT EXISTS inventory_lots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id),
    location_id INTEGER NOT NULL REFERENCES locations(id),
    qty REAL NOT NULL DEFAULT 0.0,
    unit_cost REAL NOT NULL DEFAULT 0.0,
    line_total_cost REAL NOT NULL DEFAULT 0.0,
    received_date TEXT,
    source_ref TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_inv_lots_prod_loc ON inventory_lots(product_id, location_id);

-- 36. Órdenes marcadas como apuesta por Dirección (Complemento 15 dic Sec. 3, 8, 11)
CREATE TABLE IF NOT EXISTS purchase_order_bets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    po_id INTEGER REFERENCES purchase_orders(id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    reason TEXT NOT NULL,
    review_date TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_by TEXT NOT NULL,
    on_behalf_of TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_po_bets_prod_active ON purchase_order_bets(product_id, active, review_date);

-- 37. Cortes guardados inmutables de Análisis de inventario (Complemento 15 dic Sec. 5, 10)
CREATE TABLE IF NOT EXISTS inventory_analysis_cuts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cut_date TEXT NOT NULL,
    cut_type TEXT NOT NULL CHECK (cut_type IN ('quincenal', 'mensual', 'manual')),
    is_rotation_cut INTEGER NOT NULL DEFAULT 0,
    params_json TEXT NOT NULL DEFAULT '{}',
    header_json TEXT NOT NULL DEFAULT '{}',
    summary_json TEXT NOT NULL DEFAULT '{}',
    summary_text TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_by TEXT NOT NULL,
    on_behalf_of TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_inv_cuts_date ON inventory_analysis_cuts(cut_date DESC, id DESC);

CREATE TRIGGER IF NOT EXISTS trg_inv_cuts_no_update
BEFORE UPDATE ON inventory_analysis_cuts
BEGIN
    SELECT RAISE(ABORT, 'inventory_analysis_cuts es inalterable');
END;

CREATE TRIGGER IF NOT EXISTS trg_inv_cuts_no_delete
BEFORE DELETE ON inventory_analysis_cuts
BEGIN
    SELECT RAISE(ABORT, 'inventory_analysis_cuts es inalterable');
END;

-- 38. Filas de sugerencia y seguimiento por corte (pendiente / aceptada / rechazada / ejecutada local)
CREATE TABLE IF NOT EXISTS inventory_analysis_cut_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cut_id INTEGER NOT NULL REFERENCES inventory_analysis_cuts(id),
    block_key TEXT NOT NULL,
    product_id INTEGER REFERENCES products(id),
    store_id INTEGER REFERENCES stores(id),
    target_store_id INTEGER REFERENCES stores(id),
    paired_product_id INTEGER REFERENCES products(id),
    movement TEXT NOT NULL DEFAULT '',
    days_no_sale INTEGER,
    suggested_discount_pct REAL,
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pendiente' CHECK (status IN ('pendiente', 'aceptada', 'rechazada', 'ejecutada')),
    status_reason TEXT NOT NULL DEFAULT '',
    decided_by TEXT,
    decided_at TEXT,
    executed_at TEXT,
    linked_entity_type TEXT,
    linked_entity_id INTEGER,
    sales_30d_after REAL,
    sales_60d_after REAL,
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_inv_cut_items_cut ON inventory_analysis_cut_items(cut_id, block_key);
CREATE INDEX IF NOT EXISTS ix_inv_cut_items_store ON inventory_analysis_cut_items(cut_id, store_id, status);

-- 39. Revisiones obligatorias de regreso a CEDIS en 2 momentos (Tienda + Almacén CEDIS local — Sec. 14)
CREATE TABLE IF NOT EXISTS return_inspections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exchange_request_id INTEGER REFERENCES exchange_requests(id),
    exchange_line_id INTEGER REFERENCES exchange_request_lines(id),
    cut_id INTEGER REFERENCES inventory_analysis_cuts(id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    origin_store_id INTEGER NOT NULL REFERENCES stores(id),
    qty INTEGER NOT NULL DEFAULT 1,
    floor_days_at_return INTEGER NOT NULL DEFAULT 0,
    stage TEXT NOT NULL CHECK (stage IN ('tienda', 'cedis')),
    checklist_json TEXT NOT NULL DEFAULT '{}',
    matches_store_declaration INTEGER,
    verdict TEXT NOT NULL DEFAULT 'pendiente'
        CHECK (verdict IN ('pendiente', 'buen_estado', 'detalle_reparable', 'no_apta')),
    destination_location_type TEXT,
    notes TEXT NOT NULL DEFAULT '',
    inspected_by TEXT NOT NULL,
    inspected_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_ret_insp_prod_stage ON return_inspections(product_id, stage, verdict);
CREATE INDEX IF NOT EXISTS ix_ret_insp_req ON return_inspections(exchange_request_id, exchange_line_id);

-- 40. Fotos de revisión en tienda (mínimo 2 fotos obligatorias antes de salir — Sec. 14)
CREATE TABLE IF NOT EXISTS return_inspection_photos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    inspection_id INTEGER NOT NULL REFERENCES return_inspections(id),
    filename TEXT NOT NULL,
    file_key TEXT NOT NULL,
    mime_type TEXT NOT NULL DEFAULT 'image/jpeg',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    uploaded_by TEXT NOT NULL,
    uploaded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_ret_insp_photos_insp ON return_inspection_photos(inspection_id);

-- 41. Marca por unidad/lote "estuvo en exhibición" tras regreso en buen estado a CEDIS (Sec. 14)
CREATE TABLE IF NOT EXISTS unit_exhibition_flags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id),
    location_id INTEGER REFERENCES locations(id),
    origin_store_id INTEGER REFERENCES stores(id),
    source_inspection_id INTEGER REFERENCES return_inspections(id),
    qty INTEGER NOT NULL DEFAULT 1,
    floor_days INTEGER NOT NULL DEFAULT 0,
    flag_label TEXT NOT NULL DEFAULT 'estuvo en exhibición',
    returned_date TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_unit_exh_flags_prod ON unit_exhibition_flags(product_id, active);

-- 42. Reglas anti ida-y-vuelta: cooldown 90 días misma tienda / 60 días Almacén sin exhibir (Sec. 14)
CREATE TABLE IF NOT EXISTS movement_cooldowns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id),
    store_id INTEGER REFERENCES stores(id),
    cooldown_kind TEXT NOT NULL CHECK (cooldown_kind IN ('resuggest_store_90d', 'almacen_sin_exhibir_60d')),
    started_date TEXT NOT NULL,
    until_date TEXT NOT NULL,
    source_entity_type TEXT NOT NULL DEFAULT '',
    source_entity_id INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_cooldowns_lookup ON movement_cooldowns(product_id, cooldown_kind, until_date);

-- 43. Reporte de migración de descuentos a múltiplos de 5 (Complemento 15 dic Sec. 6)
CREATE TABLE IF NOT EXISTS discount_migration_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id),
    sku TEXT NOT NULL,
    product_name TEXT NOT NULL DEFAULT '',
    old_discount_pct REAL NOT NULL,
    new_discount_pct REAL NOT NULL,
    migrated_by TEXT NOT NULL,
    migrated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_disc_mig_prod ON discount_migration_log(product_id, migrated_at DESC);

-- 44. Sesiones de compra por categoría y canastas de importación (Complemento Sesión de Compra)
CREATE TABLE IF NOT EXISTS purchase_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL DEFAULT 'semanal'
        CHECK (kind IN ('semanal', 'canasta_importacion')),
    category TEXT,
    supplier_id INTEGER REFERENCES suppliers(id),
    status TEXT NOT NULL DEFAULT 'abierta'
        CHECK (status IN ('abierta', 'cerrada')),
    scheduled_date TEXT NOT NULL,
    responsible_user_id INTEGER REFERENCES users(id),
    responsible_name TEXT NOT NULL DEFAULT '',
    opened_by TEXT NOT NULL,
    opened_at TEXT NOT NULL,
    closed_by TEXT,
    closed_at TEXT,
    budget_override_approved_by TEXT,
    budget_override_approved_at TEXT,
    budget_override_limit REAL,
    budget_override_reason TEXT NOT NULL DEFAULT '',
    close_summary_json TEXT NOT NULL DEFAULT '{}',
    version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS ix_ps_kind_status ON purchase_sessions(kind, status);
CREATE INDEX IF NOT EXISTS ix_ps_category_status ON purchase_sessions(category, status);
CREATE INDEX IF NOT EXISTS ix_ps_supplier_status ON purchase_sessions(supplier_id, status);
CREATE UNIQUE INDEX IF NOT EXISTS ux_ps_open_import_basket
    ON purchase_sessions(supplier_id)
    WHERE kind = 'canasta_importacion' AND status = 'abierta' AND supplier_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ux_ps_open_weekly_category
    ON purchase_sessions(category)
    WHERE kind = 'semanal' AND status = 'abierta' AND category IS NOT NULL;

-- 45. Líneas por sesión de compra / canasta con anti-duplicidad a nivel BD
CREATE TABLE IF NOT EXISTS purchase_session_lines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES purchase_sessions(id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    supplier_id INTEGER NOT NULL REFERENCES suppliers(id),
    category TEXT NOT NULL DEFAULT '',
    subcategory TEXT NOT NULL DEFAULT '',
    suggested_qty_snapshot REAL NOT NULL DEFAULT 0.0,
    qty REAL NOT NULL DEFAULT 0.0,
    qty_edited INTEGER NOT NULL DEFAULT 0,
    qty_edited_by TEXT,
    qty_edited_at TEXT,
    state TEXT NOT NULL DEFAULT 'sugerido'
        CHECK (state IN (
            'sugerido', 'seleccionado', 'en_previsualizacion',
            'aprobado', 'oc_borrador', 'oc_confirmada',
            'pospuesto', 'descartado', 'ya_cubierto'
        )),
    reason_code TEXT NOT NULL DEFAULT '',
    reason_text TEXT NOT NULL DEFAULT '',
    review_date TEXT,
    unit_cost_no_iva REAL NOT NULL DEFAULT 0.0,
    unit_cost_with_iva REAL NOT NULL DEFAULT 0.0,
    landed_unit_cost REAL NOT NULL DEFAULT 0.0,
    cbm_unit REAL NOT NULL DEFAULT 0.0,
    is_red_line INTEGER NOT NULL DEFAULT 0,
    is_top_stockout INTEGER NOT NULL DEFAULT 0,
    source_session_id INTEGER REFERENCES purchase_sessions(id),
    source_category TEXT NOT NULL DEFAULT '',
    proposal_id INTEGER REFERENCES order_proposals(id),
    proposal_line_id INTEGER REFERENCES order_proposal_lines(id),
    po_id INTEGER REFERENCES purchase_orders(id),
    po_line_id INTEGER REFERENCES purchase_order_lines(id),
    odoo_ref TEXT,
    pending_resolved_at TEXT,
    pending_resolved_by TEXT,
    updated_by TEXT,
    updated_at TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    UNIQUE(session_id, product_id)
);
CREATE INDEX IF NOT EXISTS ix_psl_session_state ON purchase_session_lines(session_id, state);
CREATE INDEX IF NOT EXISTS ix_psl_product_state ON purchase_session_lines(product_id, state);
CREATE INDEX IF NOT EXISTS ix_psl_pending_red ON purchase_session_lines(is_red_line, state, pending_resolved_at);
CREATE UNIQUE INDEX IF NOT EXISTS ux_psl_active_product
    ON purchase_session_lines(product_id)
    WHERE state IN ('seleccionado', 'en_previsualizacion', 'aprobado', 'oc_borrador');

-- 46. Trazabilidad multi-categoría en OC fusionadas dentro de ventana de corte (Criterio d)
CREATE TABLE IF NOT EXISTS purchase_order_sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    po_id INTEGER NOT NULL REFERENCES purchase_orders(id),
    proposal_id INTEGER REFERENCES order_proposals(id),
    session_id INTEGER REFERENCES purchase_sessions(id),
    category TEXT NOT NULL DEFAULT '',
    lines_count INTEGER NOT NULL DEFAULT 0,
    subtotal_no_iva REAL NOT NULL DEFAULT 0.0,
    added_by TEXT NOT NULL,
    added_at TEXT NOT NULL,
    approved_by TEXT,
    approved_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_posrc_po ON purchase_order_sources(po_id);
CREATE INDEX IF NOT EXISTS ix_posrc_session ON purchase_order_sources(session_id);

-- 47. Histórico de aprendizaje del sugerido por sesión, categoría y proveedor (Sec. 10)
CREATE TABLE IF NOT EXISTS purchase_session_learning (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id INTEGER NOT NULL REFERENCES purchase_sessions(id),
    category TEXT NOT NULL,
    supplier_id INTEGER REFERENCES suppliers(id),
    supplier_name TEXT NOT NULL DEFAULT '',
    suggested_lines_count INTEGER NOT NULL DEFAULT 0,
    accepted_lines_count INTEGER NOT NULL DEFAULT 0,
    modified_qty_lines_count INTEGER NOT NULL DEFAULT 0,
    postponed_lines_count INTEGER NOT NULL DEFAULT 0,
    discarded_lines_count INTEGER NOT NULL DEFAULT 0,
    accepted_pct REAL NOT NULL DEFAULT 0.0,
    modified_pct REAL NOT NULL DEFAULT 0.0,
    discard_reasons_json TEXT NOT NULL DEFAULT '{}',
    recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_psl_learn_cat_sup ON purchase_session_learning(category, supplier_id);

-- Índices compuestos para filtros, joins y lecturas rápidas sobre catálogo real (4,258+ SKUs)
CREATE INDEX IF NOT EXISTS ix_products_archived_id ON products(archived, id);
CREATE INDEX IF NOT EXISTS ix_products_archived_cat ON products(archived, category);
CREATE INDEX IF NOT EXISTS ix_products_archived_status ON products(archived, status);
CREATE INDEX IF NOT EXISTS ix_products_archived_sup ON products(archived, supplier_id);
CREATE INDEX IF NOT EXISTS ix_inv_loc_prod ON inventory_balances(location_id, product_id);
CREATE INDEX IF NOT EXISTS ix_po_status_prom ON purchase_orders(status, current_promised_date);
CREATE INDEX IF NOT EXISTS ix_pol_status_prod ON purchase_order_lines(line_status, product_id);
CREATE INDEX IF NOT EXISTS ix_sales_channel_date ON sales_history(channel, sale_date);
CREATE INDEX IF NOT EXISTS ix_sales_prod_store_date ON sales_history(product_id, store_id, sale_date);
CREATE INDEX IF NOT EXISTS ix_snapshots_loc_date ON daily_snapshots(location_id, snapshot_date);
CREATE INDEX IF NOT EXISTS ix_audit_user_created ON audit_log(username, created_at);
CREATE INDEX IF NOT EXISTS ix_audit_field_created ON audit_log(field_name, created_at);
CREATE INDEX IF NOT EXISTS ix_audit_user_field ON audit_log(username, field_name);
CREATE INDEX IF NOT EXISTS ix_panel_cache_computed ON panel_cache(computed_at);
CREATE INDEX IF NOT EXISTS ix_panel_cache_sem_top ON panel_cache(semaphore_overall, is_top);
CREATE INDEX IF NOT EXISTS ix_panel_cache_overdue90 ON panel_cache(has_overdue_po_90d);
CREATE INDEX IF NOT EXISTS ix_comments_prod_status ON comments_tasks(product_id, status);
CREATE INDEX IF NOT EXISTS ix_exchange_lines_req ON exchange_request_lines(request_id);
CREATE INDEX IF NOT EXISTS ix_discount_lines_batch ON discount_batch_lines(batch_id);
CREATE INDEX IF NOT EXISTS ix_proposal_lines_prop ON order_proposal_lines(proposal_id);
CREATE INDEX IF NOT EXISTS ix_delegates_active ON approval_delegates(delegate_user_id, active, start_date, end_date);
CREATE INDEX IF NOT EXISTS ix_users_lower_username ON users(LOWER(username));

-- 48. Bitácora inalterable de cambios de categoría CREATA (Complemento 22 dic Sec. 5.9)
CREATE TABLE IF NOT EXISTS product_category_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER NOT NULL REFERENCES products(id),
    changed_at TEXT NOT NULL,
    old_category TEXT NOT NULL DEFAULT '',
    new_category TEXT NOT NULL CHECK (
        new_category IN (
            'TOP', 'EXMAE', 'LINE', 'NEW', 'DESCON',
            'SPEC', 'PROJECT', 'SERV', 'TALLER', 'ARCHIVADO'
        )
    ),
    reason TEXT NOT NULL DEFAULT '',
    proposed_by TEXT NOT NULL DEFAULT 'sistema',
    confirmed_by TEXT,
    approved_by TEXT NOT NULL,
    change_source TEXT NOT NULL DEFAULT 'manual_panel' CHECK (
        change_source IN ('calculo_mensual', 'new_60d', 'carga_inicial', 'manual_panel', 'sync_odoo', 'migracion')
    ),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_prod_cat_hist_prod ON product_category_history(product_id, id DESC);
CREATE INDEX IF NOT EXISTS ix_prod_cat_hist_date ON product_category_history(changed_at DESC);

CREATE TRIGGER IF NOT EXISTS trg_prod_cat_hist_no_update
BEFORE UPDATE ON product_category_history
BEGIN
    SELECT RAISE(ABORT, 'product_category_history es inalterable');
END;

CREATE TRIGGER IF NOT EXISTS trg_prod_cat_hist_no_delete
BEFORE DELETE ON product_category_history
BEGIN
    SELECT RAISE(ABORT, 'product_category_history es inalterable');
END;

-- 49. Caché SQLite de metadatos del índice de fotos (SOLO LECTURA, 0 bytes de imagen en disco)
CREATE TABLE IF NOT EXISTS photo_index_cache (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    folder_tag TEXT NOT NULL DEFAULT '',
    key_name TEXT NOT NULL DEFAULT '',
    file_id TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    stem TEXT NOT NULL DEFAULT '',
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    file_size INTEGER NOT NULL DEFAULT 0,
    thumbnail_url TEXT NOT NULL DEFAULT '',
    is_finish INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_photo_idx_source_tag ON photo_index_cache(source, folder_tag);
CREATE INDEX IF NOT EXISTS ix_photo_idx_file_id ON photo_index_cache(file_id);
"""


DEFAULT_ROLE_PERMISSIONS_SEED: Dict[str, Dict[str, Any]] = {
    "direccion": {
        "spaces": ["analisis", "analisis_inventario", "configuracion", "inicio", "panel_maestro", "presupuesto", "promociones", "tiendas"],
        "capabilities": {
            "fields": [
                "base_product_id",
                "category_pinned",
                "comments",
                "creata_category",
                "manual_discount_pct",
                "manual_order_qty",
                "parameters",
                "product_certify",
                "simplified_max_qty",
                "simplified_min_qty",
                "top_subcategory_size",
            ],
            "actions": [
                "admin_manage_delegates",
                "admin_manage_users",
                "budget_apply_simulator",
                "category_proposal_approve_top_exmae",
                "category_proposal_confirm",
                "discount_batch_apply",
                "discount_batch_cancel",
                "discount_batch_schedule",
                "discount_margin_cut",
                "discount_off_ladder",
                "import_basket_close",
                "import_excel",
                "inventory_analysis_approve",
                "inventory_analysis_convert",
                "inventory_analysis_inspect_cedis",
                "inventory_analysis_inspect_store",
                "inventory_analysis_po_action",
                "inventory_analysis_po_bet",
                "inventory_analysis_rotation_cut",
                "inventory_analysis_store_accept",
                "po_cancel",
                "po_confirm",
                "po_request_date",
                "product_create",
                "product_onboarding_approve",
                "proposal_decide",
                "proposal_merge_po",
                "proposal_return",
                "proposal_submit",
                "purchase_budget_override",
                "purchase_session_manage",
                "store_capacity_edit",
            ],
            "can_access_panel": True,
            "hide_financials": False,
            "own_store_only": False,
        },
    },
    "compras": {
        "spaces": ["analisis", "analisis_inventario", "configuracion", "inicio", "panel_maestro", "presupuesto", "promociones", "tiendas"],
        "capabilities": {
            "fields": [
                "cbm",
                "comments",
                "cost",
                "dimensions",
                "list_price",
                "manual_order_qty",
                "min_order_qty",
                "order_multiple",
                "product_certify",
                "production_days",
                "set_number",
                "set_qty_per_set",
                "set_role",
                "simplified_max_qty",
                "simplified_min_qty",
                "supplier_freight",
                "supplier_payment_terms",
                "supplier_sku",
            ],
            "actions": [
                "import_basket_close",
                "import_excel",
                "inventory_analysis_po_action",
                "po_cancel",
                "po_confirm",
                "po_request_date",
                "product_create",
                "proposal_submit",
                "purchase_session_manage",
            ],
            "can_access_panel": True,
            "hide_financials": False,
            "own_store_only": False,
        },
    },
    "gerente_comercial": {
        "spaces": ["analisis", "analisis_inventario", "configuracion", "inicio", "panel_maestro", "presupuesto", "promociones", "tiendas"],
        "capabilities": {
            "fields": [
                "allowed_cities_json",
                "allowed_formats_json",
                "base_product_id",
                "category_pinned",
                "characteristics_json",
                "comments",
                "creata_category",
                "is_top_manual",
                "list_price",
                "manual_discount_pct",
                "peak_classification",
                "product_certify",
                "replaces_product_id",
                "set_number",
                "set_qty_per_set",
                "set_role",
                "status",
                "store_exceptions",
            ],
            "actions": [
                "admin_manage_delegates",
                "category_proposal_confirm",
                "discount_batch_apply",
                "discount_batch_cancel",
                "discount_batch_schedule",
                "discount_off_ladder",
                "exchange_approve",
                "exchange_submit",
                "inventory_analysis_convert",
                "inventory_analysis_inspect_store",
                "inventory_analysis_store_accept",
                "product_create",
                "rezagado_clock_control",
                "stockout_notice",
                "store_capacity_edit",
                "store_move_floor",
            ],
            "can_access_panel": True,
            "hide_financials": False,
            "own_store_only": False,
        },
    },
    "gerente_tienda": {
        "spaces": ["analisis_inventario", "inicio", "panel_maestro", "promociones", "tiendas"],
        "capabilities": {
            "fields": ["comments"],
            "actions": [
                "exchange_submit",
                "inventory_analysis_inspect_store",
                "inventory_analysis_store_accept",
                "stockout_notice",
                "store_capacity_edit",
                "store_move_floor",
            ],
            "can_access_panel": True,
            "hide_financials": True,
            "own_store_only": True,
        },
    },
    "almacen": {
        "spaces": ["analisis", "analisis_inventario", "configuracion", "inicio", "panel_maestro", "presupuesto", "promociones", "tiendas"],
        "capabilities": {
            "fields": ["comments"],
            "actions": ["inventory_analysis_inspect_cedis", "store_move_floor"],
            "can_access_panel": True,
            "hide_financials": False,
            "own_store_only": False,
        },
    },
    "administrador": {
        "spaces": ["analisis", "analisis_inventario", "configuracion", "inicio", "panel_maestro", "presupuesto", "promociones", "tiendas"],
        "capabilities": {
            "fields": [],
            "actions": ["admin_manage_delegates", "import_excel"],
            "can_access_panel": True,
            "hide_financials": False,
            "own_store_only": False,
        },
    },
    "asesor_ventas": {
        "spaces": [],
        "capabilities": {
            "fields": [],
            "actions": [],
            "can_access_panel": False,
            "hide_financials": True,
            "own_store_only": True,
        },
    },
}


def _migrate_direccion_discount_permissions(conn: sqlite3.Connection) -> None:
    """Agrega de forma idempotente permisos de edición/programación de descuentos al rol `direccion` en BDs existentes."""
    row = conn.execute(
        "SELECT capabilities_json, updated_by FROM role_permissions WHERE role = 'direccion'"
    ).fetchone()
    if not row:
        return
    try:
        caps = json.loads(row["capabilities_json"] or "{}")
    except Exception:
        caps = {}
    if not isinstance(caps, dict):
        caps = {}
    fields = list(caps.get("fields") or [])
    actions = list(caps.get("actions") or [])
    changed = False
    if "manual_discount_pct" not in fields:
        fields.append("manual_discount_pct")
        changed = True
    for act in ("discount_batch_schedule", "discount_batch_apply", "discount_batch_cancel"):
        if act not in actions:
            actions.append(act)
            changed = True
    if changed:
        caps["fields"] = sorted(set(fields))
        caps["actions"] = sorted(set(actions))
        conn.execute(
            "UPDATE role_permissions SET capabilities_json = ?, updated_at = ? WHERE role = 'direccion'",
            (json.dumps(caps, ensure_ascii=False), now_iso()),
        )


FULL_PERMISSIONS_USER_EMAILS: Tuple[str, ...] = (
    "santiago.torres@grupoanipa.com",
    "santiago.torres@creatamuebles.com",
)


def ensure_santiago_full_permissions(conn: sqlite3.Connection) -> int:
    """Otorga de forma idempotente todos los espacios, campos editables y acciones operativas
    a las cuentas corporativas de Santiago Torres (filtrando estrictamente por correo/username,
    sin afectar al usuario demo `direccion` ni la exclusividad técnica `is_system_owner`)."""
    all_spaces = sorted({sp for spec in DEFAULT_ROLE_PERMISSIONS_SEED.values() for sp in spec.get("spaces", ())})
    all_fields = sorted(
        {
            f
            for spec in DEFAULT_ROLE_PERMISSIONS_SEED.values()
            for f in (spec.get("capabilities") or {}).get("fields", ())
        }
    )
    all_actions = sorted(
        {
            a
            for spec in DEFAULT_ROLE_PERMISSIONS_SEED.values()
            for a in (spec.get("capabilities") or {}).get("actions", ())
            if a != "admin_manage_users"
        }
    )
    full_payload = json.dumps(
        {
            "spaces": all_spaces,
            "fields": all_fields,
            "actions": all_actions,
            "can_access_panel": True,
            "hide_financials": False,
            "own_store_only": False,
        },
        ensure_ascii=False,
    )
    ph = ",".join("?" for _ in FULL_PERMISSIONS_USER_EMAILS)
    cur = conn.execute(
        f"""
        UPDATE users
        SET custom_permissions_json = ?
        WHERE (
            LOWER(username) IN ({ph})
            OR LOWER(COALESCE(email, '')) IN ({ph})
            OR LOWER(COALESCE(alt_email, '')) IN ({ph})
        )
          AND LOWER(username) <> 'direccion'
        """,
        (full_payload,) + FULL_PERMISSIONS_USER_EMAILS * 3,
    )
    return int(cur.rowcount or 0)


def _migrate_inventory_analysis_permissions(conn: sqlite3.Connection) -> None:
    """Agrega de forma idempotente el 8.º espacio `analisis_inventario` y sus acciones (Sec. 1-14) en BDs existentes."""
    role_actions = {
        "direccion": (
            "discount_margin_cut",
            "discount_off_ladder",
            "inventory_analysis_approve",
            "inventory_analysis_convert",
            "inventory_analysis_inspect_cedis",
            "inventory_analysis_inspect_store",
            "inventory_analysis_po_action",
            "inventory_analysis_po_bet",
            "inventory_analysis_rotation_cut",
            "inventory_analysis_store_accept",
        ),
        "gerente_comercial": (
            "discount_off_ladder",
            "inventory_analysis_convert",
            "inventory_analysis_inspect_store",
            "inventory_analysis_store_accept",
        ),
        "compras": ("inventory_analysis_po_action",),
        "gerente_tienda": (
            "inventory_analysis_inspect_store",
            "inventory_analysis_store_accept",
        ),
        "almacen": ("inventory_analysis_inspect_cedis",),
        "administrador": (),
    }
    now = now_iso()
    for role_name, req_actions in role_actions.items():
        row = conn.execute(
            "SELECT spaces_json, capabilities_json FROM role_permissions WHERE role = ?",
            (role_name,),
        ).fetchone()
        if not row:
            continue
        try:
            spaces = list(json.loads(row["spaces_json"] or "[]"))
        except Exception:
            spaces = []
        try:
            caps = json.loads(row["capabilities_json"] or "{}")
        except Exception:
            caps = {}
        if not isinstance(caps, dict):
            caps = {}
        actions = list(caps.get("actions") or [])
        changed = False
        if "analisis_inventario" not in spaces:
            spaces.append("analisis_inventario")
            changed = True
        for act in req_actions:
            if act not in actions:
                actions.append(act)
                changed = True
        if changed:
            caps["actions"] = sorted(set(actions))
            conn.execute(
                "UPDATE role_permissions SET spaces_json = ?, capabilities_json = ?, updated_at = ? WHERE role = ?",
                (
                    json.dumps(sorted(set(spaces)), ensure_ascii=False),
                    json.dumps(caps, ensure_ascii=False),
                    now,
                    role_name,
                ),
            )


def _migrate_locations_and_exchanges_for_sec14(conn: sqlite3.Connection) -> None:
    """Migra de forma segura e idempotente `locations` (`cedis_revision`) y `exchange_requests`/`exchange_request_lines` (`en_revision` y campos Sec. 14)."""
    loc_ddl_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='locations'"
    ).fetchone()
    loc_ddl = str(loc_ddl_row[0] or "") if loc_ddl_row else ""
    if loc_ddl and "cedis_revision" not in loc_ddl:
        if conn.in_transaction:
            conn.commit()
        conn.execute("PRAGMA foreign_keys = OFF;")
        try:
            conn.execute("DROP TABLE IF EXISTS locations__sec14_new;")
            conn.execute(
                """
                CREATE TABLE locations__sec14_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL,
                    location_type TEXT NOT NULL CHECK (
                        location_type IN (
                            'cedis', 'cedis_revision', 'store_floor', 'store_warehouse',
                            'rezagados', 'reparaciones', 'outlet',
                            'incompletos', 'garantias', 'mermas', 'consignas'
                        )
                    ),
                    store_id INTEGER REFERENCES stores(id),
                    is_sellable INTEGER NOT NULL DEFAULT 0,
                    active INTEGER NOT NULL DEFAULT 1
                );
                """
            )
            conn.execute(
                """
                INSERT INTO locations__sec14_new (id, code, name, location_type, store_id, is_sellable, active)
                SELECT id, code, name, location_type, store_id, is_sellable, active FROM locations;
                """
            )
            conn.execute("DROP TABLE locations;")
            conn.execute("ALTER TABLE locations__sec14_new RENAME TO locations;")
            conn.commit()
        finally:
            conn.execute("PRAGMA foreign_keys = ON;")

    conn.execute(
        """
        INSERT OR IGNORE INTO locations (code, name, location_type, store_id, is_sellable, active)
        VALUES ('CEDIS_REVISION', 'CEDIS Revisión (regresos)', 'cedis_revision', NULL, 0, 1)
        """
    )

    er_ddl_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='exchange_requests'"
    ).fetchone()
    er_ddl = str(er_ddl_row[0] or "") if er_ddl_row else ""
    if er_ddl and "en_revision" not in er_ddl:
        if conn.in_transaction:
            conn.commit()
        conn.execute("PRAGMA foreign_keys = OFF;")
        try:
            er_cols = {r[1] for r in conn.execute("PRAGMA table_info(exchange_requests);").fetchall()}
            cut_col = "cut_id" if "cut_id" in er_cols else "NULL"
            conn.execute("DROP TABLE IF EXISTS exchange_requests__sec14_new;")
            conn.execute(
                """
                CREATE TABLE exchange_requests__sec14_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    store_id INTEGER NOT NULL REFERENCES stores(id),
                    cut_date TEXT NOT NULL,
                    cut_id INTEGER,
                    status TEXT NOT NULL DEFAULT 'enviada'
                        CHECK (status IN ('enviada', 'aprobada', 'programada', 'en_revision', 'realizada', 'rechazada')),
                    created_by TEXT NOT NULL,
                    approved_by TEXT,
                    on_behalf_of TEXT,
                    reason TEXT NOT NULL DEFAULT '',
                    odoo_transfer_ref TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                f"""
                INSERT INTO exchange_requests__sec14_new (
                    id, store_id, cut_date, cut_id, status, created_by, approved_by,
                    on_behalf_of, reason, odoo_transfer_ref, created_at, updated_at
                )
                SELECT id, store_id, cut_date, {cut_col}, status, created_by, approved_by,
                       on_behalf_of, reason, odoo_transfer_ref, created_at, updated_at
                FROM exchange_requests;
                """
            )
            conn.execute("DROP TABLE exchange_requests;")
            conn.execute("ALTER TABLE exchange_requests__sec14_new RENAME TO exchange_requests;")
            conn.commit()
        finally:
            conn.execute("PRAGMA foreign_keys = ON;")
    else:
        er_cols = {r[1] for r in conn.execute("PRAGMA table_info(exchange_requests);").fetchall()}
        if er_cols and "cut_id" not in er_cols:
            conn.execute("ALTER TABLE exchange_requests ADD COLUMN cut_id INTEGER;")

    erl_ddl_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='exchange_request_lines'"
    ).fetchone()
    erl_ddl = str(erl_ddl_row[0] or "") if erl_ddl_row else ""
    if erl_ddl and "en_revision" not in erl_ddl:
        if conn.in_transaction:
            conn.commit()
        conn.execute("PRAGMA foreign_keys = OFF;")
        try:
            erl_cols = {r[1] for r in conn.execute("PRAGMA table_info(exchange_request_lines);").fetchall()}
            mk_col = "movement_kind" if "movement_kind" in erl_cols else "''"
            sg_col = "set_group_key" if "set_group_key" in erl_cols else "NULL"
            ia_col = "is_approximate_set" if "is_approximate_set" in erl_cols else "0"
            conn.execute("DROP TABLE IF EXISTS exchange_request_lines__sec14_new;")
            conn.execute(
                """
                CREATE TABLE exchange_request_lines__sec14_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    request_id INTEGER NOT NULL REFERENCES exchange_requests(id),
                    direction TEXT NOT NULL CHECK (direction IN ('sale', 'entra')),
                    product_id INTEGER NOT NULL REFERENCES products(id),
                    qty INTEGER NOT NULL DEFAULT 1,
                    from_location_id INTEGER REFERENCES locations(id),
                    to_location_id INTEGER REFERENCES locations(id),
                    paired_product_id INTEGER REFERENCES products(id),
                    movement_kind TEXT NOT NULL DEFAULT '',
                    set_group_key TEXT,
                    is_approximate_set INTEGER NOT NULL DEFAULT 0,
                    reason TEXT NOT NULL DEFAULT '',
                    line_status TEXT NOT NULL DEFAULT 'pendiente'
                        CHECK (line_status IN ('pendiente', 'aprobada', 'en_revision', 'realizada', 'rechazada'))
                );
                """
            )
            conn.execute(
                f"""
                INSERT INTO exchange_request_lines__sec14_new (
                    id, request_id, direction, product_id, qty, from_location_id, to_location_id,
                    paired_product_id, movement_kind, set_group_key, is_approximate_set, reason, line_status
                )
                SELECT id, request_id, direction, product_id, qty, from_location_id, to_location_id,
                       paired_product_id, {mk_col}, {sg_col}, {ia_col}, reason, line_status
                FROM exchange_request_lines;
                """
            )
            conn.execute("DROP TABLE exchange_request_lines;")
            conn.execute("ALTER TABLE exchange_request_lines__sec14_new RENAME TO exchange_request_lines;")
            conn.execute("CREATE INDEX IF NOT EXISTS ix_exchange_lines_req ON exchange_request_lines(request_id);")
            conn.commit()
        finally:
            conn.execute("PRAGMA foreign_keys = ON;")
    else:
        erl_cols = {r[1] for r in conn.execute("PRAGMA table_info(exchange_request_lines);").fetchall()}
        if erl_cols and "movement_kind" not in erl_cols:
            conn.execute("ALTER TABLE exchange_request_lines ADD COLUMN movement_kind TEXT NOT NULL DEFAULT '';")
        if erl_cols and "set_group_key" not in erl_cols:
            conn.execute("ALTER TABLE exchange_request_lines ADD COLUMN set_group_key TEXT;")
        if erl_cols and "is_approximate_set" not in erl_cols:
            conn.execute("ALTER TABLE exchange_request_lines ADD COLUMN is_approximate_set INTEGER NOT NULL DEFAULT 0;")


def ensure_default_role_permissions(conn: sqlite3.Connection) -> None:
    """Precarga de forma idempotente `role_permissions` con los permisos base de los 7 roles."""
    now = now_iso()
    for role_name, spec in DEFAULT_ROLE_PERMISSIONS_SEED.items():
        conn.execute(
            """
            INSERT OR IGNORE INTO role_permissions (role, spaces_json, capabilities_json, updated_by, updated_at)
            VALUES (?, ?, ?, 'sistema', ?)
            """,
            (
                role_name,
                json.dumps(spec["spaces"], ensure_ascii=False),
                json.dumps(spec["capabilities"], ensure_ascii=False),
                now,
            ),
        )
    _migrate_direccion_discount_permissions(conn)
    _migrate_inventory_analysis_permissions(conn)


def _enforce_temp_password_change_flag(conn: sqlite3.Connection) -> int:
    """Marca `must_change_password = 1` de forma idempotente en cuentas reales activas
    que aún conservan la contraseña temporal inicial (`1234`).

    Garantiza que una BD existente (p. ej. GitHub Codespace previo a `must_change_password`)
    exija el cambio de clave al reiniciar sin afectar a cuentas que ya cambiaron su clave
    ni a los usuarios demo de `seed_data.py`.
    """
    rows = conn.execute(
        """
        SELECT u.id, u.password_hash
        FROM users u
        WHERE u.active = 1
          AND u.username LIKE '%@%'
          AND COALESCE(u.must_change_password, 0) = 0
          AND COALESCE(u.password_hash, '') <> ''
          AND NOT EXISTS (
              SELECT 1
              FROM audit_log a
              WHERE a.entity_type = 'user'
                AND a.entity_id = u.id
                AND a.field_name = 'password_change'
          )
        """
    ).fetchall()
    if not rows:
        return 0
    try:
        from werkzeug.security import check_password_hash
    except ImportError:
        return 0

    # Cache por hash idéntico (los 47 usuarios importados por lote comparten hash -> 1 sola verificación PBKDF2)
    hash_is_temp_cache: Dict[str, bool] = {}
    ids_to_flag: List[int] = []
    for row in rows:
        pwd_hash = str(row["password_hash"] or "")
        if pwd_hash not in hash_is_temp_cache:
            try:
                hash_is_temp_cache[pwd_hash] = bool(check_password_hash(pwd_hash, "1234"))
            except Exception:
                hash_is_temp_cache[pwd_hash] = False
        if hash_is_temp_cache[pwd_hash]:
            ids_to_flag.append(int(row["id"]))

    if ids_to_flag:
        conn.executemany(
            "UPDATE users SET must_change_password = 1 WHERE id = ?",
            [(uid,) for uid in ids_to_flag],
        )
    return len(ids_to_flag)


def _migrate_suppliers_table(conn: sqlite3.Connection) -> None:
    """Migra de forma segura e idempotente `suppliers` para soportar Paso 2 (69 proveedores reales,
    NULL en campos faltantes/Pendiente, nuevos campos comerciales y 0 datos bancarios), preservando IDs y FKs."""
    cols_info = {row[1]: dict(row) for row in conn.execute("PRAGMA table_info(suppliers);").fetchall()}
    ddl_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='suppliers'"
    ).fetchone()
    ddl = str(ddl_row[0] or "") if ddl_row else ""

    required_cols = (
        "sales_system_name",
        "legal_name",
        "contact_name",
        "rfc",
        "email",
        "phone",
        "supplier_type",
        "credit_event_label",
        "production_days_backup",
        "freight_certified",
        "conditions_status",
    )
    needs_rebuild = (
        int(cols_info.get("origin", {}).get("notnull", 0)) == 1
        or int(cols_info.get("currency", {}).get("notnull", 0)) == 1
        or int(cols_info.get("payment_advance_pct", {}).get("notnull", 0)) == 1
        or int(cols_info.get("credit_days", {}).get("notnull", 0)) == 1
        or int(cols_info.get("payment_trigger_event", {}).get("notnull", 0)) == 1
        or "produccion_terminada" not in ddl
        or "conditions_status = 'Pendiente'" not in ddl
        or "payment_advance_pct IS NULL AND payment_delivery_pct IS NULL" not in ddl
    )

    if needs_rebuild:
        if conn.in_transaction:
            conn.commit()
        conn.execute("PRAGMA foreign_keys = OFF;")
        try:
            conn.execute("DROP TABLE IF EXISTS suppliers__paso2_new;")
            conn.execute(
                """
                CREATE TABLE suppliers__paso2_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL UNIQUE,
                    sales_system_name TEXT,
                    legal_name TEXT,
                    contact_name TEXT,
                    rfc TEXT,
                    email TEXT,
                    phone TEXT,
                    supplier_type TEXT NOT NULL DEFAULT 'Producto'
                        CHECK (supplier_type IN ('Producto', 'Servicio')),
                    origin TEXT CHECK (origin IS NULL OR origin IN ('nacional', 'importado')),
                    currency TEXT CHECK (currency IS NULL OR currency IN ('MXN', 'USD')),
                    freight_days INTEGER,
                    freight_pct REAL,
                    freight_certified INTEGER NOT NULL DEFAULT 0,
                    payment_advance_pct REAL,
                    payment_delivery_pct REAL,
                    payment_credit_pct REAL,
                    credit_days INTEGER,
                    payment_trigger_event TEXT
                        CHECK (
                            payment_trigger_event IS NULL OR payment_trigger_event IN (
                                'orden', 'embarque', 'recepcion', 'factura', 'produccion_terminada', 'dia_28_mes'
                            )
                        ),
                    credit_event_label TEXT,
                    production_days_backup INTEGER,
                    measured_lead_time_days REAL,
                    container_cbm_capacity REAL NOT NULL DEFAULT 68.0,
                    certified_fields_json TEXT NOT NULL DEFAULT '{}',
                    conditions_status TEXT NOT NULL DEFAULT 'OK'
                        CHECK (conditions_status IN ('OK', 'Pendiente')),
                    notes TEXT NOT NULL DEFAULT '',
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    CHECK (
                        conditions_status = 'Pendiente'
                        OR (payment_advance_pct IS NULL AND payment_delivery_pct IS NULL AND payment_credit_pct IS NULL)
                        OR (
                            payment_advance_pct IS NOT NULL
                            AND payment_delivery_pct IS NOT NULL
                            AND payment_credit_pct IS NOT NULL
                            AND ROUND(payment_advance_pct + payment_delivery_pct + payment_credit_pct, 2) = 100.0
                        )
                    )
                );
                """
            )
            sel_expr = lambda col, default_sql: col if col in cols_info else default_sql
            conn.execute(
                f"""
                INSERT INTO suppliers__paso2_new (
                    id, code, name, sales_system_name, legal_name, contact_name, rfc, email, phone,
                    supplier_type, origin, currency, freight_days, freight_pct, freight_certified,
                    payment_advance_pct, payment_delivery_pct, payment_credit_pct, credit_days,
                    payment_trigger_event, credit_event_label, production_days_backup,
                    measured_lead_time_days, container_cbm_capacity, certified_fields_json,
                    conditions_status, notes, active, created_at
                )
                SELECT
                    id, code, name,
                    {sel_expr('sales_system_name', 'NULL')},
                    {sel_expr('legal_name', 'NULL')},
                    {sel_expr('contact_name', 'NULL')},
                    {sel_expr('rfc', 'NULL')},
                    {sel_expr('email', 'NULL')},
                    {sel_expr('phone', 'NULL')},
                    {sel_expr('supplier_type', "'Producto'")},
                    origin, currency, freight_days, freight_pct,
                    {sel_expr('freight_certified', '0')},
                    payment_advance_pct, payment_delivery_pct, payment_credit_pct, credit_days,
                    payment_trigger_event,
                    {sel_expr('credit_event_label', 'NULL')},
                    {sel_expr('production_days_backup', 'NULL')},
                    measured_lead_time_days, container_cbm_capacity, certified_fields_json,
                    {sel_expr('conditions_status', "'OK'")},
                    notes, active, created_at
                FROM suppliers;
                """
            )
            conn.execute("DROP TABLE suppliers;")
            conn.execute("ALTER TABLE suppliers__paso2_new RENAME TO suppliers;")
            conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.execute("PRAGMA foreign_keys = ON;")
    else:
        col_defs = {
            "sales_system_name": "TEXT",
            "legal_name": "TEXT",
            "contact_name": "TEXT",
            "rfc": "TEXT",
            "email": "TEXT",
            "phone": "TEXT",
            "supplier_type": "TEXT NOT NULL DEFAULT 'Producto'",
            "credit_event_label": "TEXT",
            "production_days_backup": "INTEGER",
            "freight_certified": "INTEGER NOT NULL DEFAULT 0",
            "conditions_status": "TEXT NOT NULL DEFAULT 'OK'",
        }
        for cname in required_cols:
            if cname not in cols_info:
                conn.execute(f"ALTER TABLE suppliers ADD COLUMN {cname} {col_defs[cname]};")

    conn.execute("CREATE INDEX IF NOT EXISTS ix_suppliers_sales_sys_name ON suppliers(LOWER(sales_system_name));")


def _migrate_sales_history_table(conn: sqlite3.Connection) -> None:
    """Migra de forma segura e idempotente `sales_history` para soportar Paso 2:
    `store_id` nullable (sucursales válidas fuera de las 4 tiendas físicas) + campos de
    descuento/validez/margen/estatus/sucursal (0 PII de clientes)."""
    cols_info = {row[1]: dict(row) for row in conn.execute("PRAGMA table_info(sales_history);").fetchall()}
    store_not_null = int(cols_info.get("store_id", {}).get("notnull", 0)) == 1

    new_col_defs = {
        "discount_amount_unit": "REAL",
        "discount_valid": "INTEGER NOT NULL DEFAULT 1",
        "margin_valid": "INTEGER NOT NULL DEFAULT 1",
        "sold_below_cost": "INTEGER NOT NULL DEFAULT 0",
        "line_total_price": "REAL",
        "line_total_cost": "REAL",
        "order_status": "TEXT",
        "order_type": "TEXT",
        "branch_name": "TEXT",
        "delivery_date": "TEXT",
        "price_includes_iva": "INTEGER NOT NULL DEFAULT 1",
    }

    if store_not_null:
        if conn.in_transaction:
            conn.commit()
        conn.execute("PRAGMA foreign_keys = OFF;")
        try:
            conn.execute("DROP TABLE IF EXISTS sales_history__paso2_new;")
            conn.execute(
                """
                CREATE TABLE sales_history__paso2_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sale_date TEXT NOT NULL,
                    folio TEXT NOT NULL,
                    product_id INTEGER NOT NULL REFERENCES products(id),
                    sku TEXT NOT NULL,
                    store_id INTEGER REFERENCES stores(id),
                    units REAL NOT NULL,
                    net_price_unit REAL NOT NULL,
                    list_price_unit REAL NOT NULL,
                    discount_pct REAL NOT NULL DEFAULT 0.0,
                    discount_estimated INTEGER NOT NULL DEFAULT 0,
                    discount_amount_unit REAL,
                    discount_valid INTEGER NOT NULL DEFAULT 1,
                    margin_valid INTEGER NOT NULL DEFAULT 1,
                    sold_below_cost INTEGER NOT NULL DEFAULT 0,
                    unit_cost REAL NOT NULL DEFAULT 0.0,
                    line_total_price REAL,
                    line_total_cost REAL,
                    order_status TEXT,
                    order_type TEXT,
                    branch_name TEXT,
                    delivery_date TEXT,
                    price_includes_iva INTEGER NOT NULL DEFAULT 1,
                    channel TEXT NOT NULL DEFAULT 'Tienda' CHECK (channel IN ('Tienda', 'Proyecto')),
                    is_special_order INTEGER NOT NULL DEFAULT 0,
                    is_return INTEGER NOT NULL DEFAULT 0,
                    peak_id INTEGER REFERENCES sales_peaks(id),
                    source TEXT NOT NULL DEFAULT 'historico'
                );
                """
            )
            sel_expr = lambda col, default_sql: col if col in cols_info else default_sql
            conn.execute(
                f"""
                INSERT INTO sales_history__paso2_new (
                    id, sale_date, folio, product_id, sku, store_id, units,
                    net_price_unit, list_price_unit, discount_pct, discount_estimated,
                    discount_amount_unit, discount_valid, margin_valid, sold_below_cost,
                    unit_cost, line_total_price, line_total_cost, order_status, order_type,
                    branch_name, delivery_date, price_includes_iva, channel,
                    is_special_order, is_return, peak_id, source
                )
                SELECT
                    id, sale_date, folio, product_id, sku, store_id, units,
                    net_price_unit, list_price_unit, discount_pct, discount_estimated,
                    {sel_expr('discount_amount_unit', 'NULL')},
                    {sel_expr('discount_valid', '1')},
                    {sel_expr('margin_valid', '1')},
                    {sel_expr('sold_below_cost', '0')},
                    unit_cost,
                    {sel_expr('line_total_price', 'NULL')},
                    {sel_expr('line_total_cost', 'NULL')},
                    {sel_expr('order_status', 'NULL')},
                    {sel_expr('order_type', 'NULL')},
                    {sel_expr('branch_name', 'NULL')},
                    {sel_expr('delivery_date', 'NULL')},
                    {sel_expr('price_includes_iva', '0')},
                    channel, is_special_order, is_return, peak_id, source
                FROM sales_history;
                """
            )
            conn.execute("DROP TABLE sales_history;")
            conn.execute("ALTER TABLE sales_history__paso2_new RENAME TO sales_history;")
            conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.execute("PRAGMA foreign_keys = ON;")
    else:
        for cname, cdef in new_col_defs.items():
            if cname not in cols_info:
                conn.execute(f"ALTER TABLE sales_history ADD COLUMN {cname} {cdef};")

    # Garantizar índices de `sales_history` (incl. tras recreación)
    conn.execute("CREATE INDEX IF NOT EXISTS ix_sales_product_date ON sales_history(product_id, sale_date);")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_sales_folio ON sales_history(folio);")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_sales_store_date ON sales_history(store_id, sale_date);")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_sales_channel_date ON sales_history(channel, sale_date);")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_sales_prod_store_date ON sales_history(product_id, store_id, sale_date);")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_sales_source ON sales_history(source);")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_sales_branch ON sales_history(branch_name);")


def _migrate_products_paso2_columns(conn: sqlite3.Connection) -> None:
    """Agrega de forma idempotente las columnas de Paso 2 en `products` (Días sin exhibirse)."""
    prod_cols = {row[1] for row in conn.execute("PRAGMA table_info(products);").fetchall()}
    additions = (
        ("first_received_date", "TEXT"),
        ("last_floor_exit_date", "TEXT"),
        ("unexhibited_since_boot", "INTEGER NOT NULL DEFAULT 0"),
        ("floor_boot_date", "TEXT"),
    )
    for cname, cdef in additions:
        if cname not in prod_cols:
            conn.execute(f"ALTER TABLE products ADD COLUMN {cname} {cdef};")


def _migrate_store_capacities_validation(conn: sqlite3.Connection) -> None:
    """Agrega de forma idempotente `validated_by` / `validated_at` a `store_capacities` (sin perder filas)."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(store_capacities);").fetchall()}
    if not cols:
        return
    for cname in ("validated_by", "validated_at"):
        if cname not in cols:
            conn.execute(f"ALTER TABLE store_capacities ADD COLUMN {cname} TEXT;")


def ensure_paso2_defaults(conn: sqlite3.Connection) -> None:
    """Precarga de forma idempotente parámetros y vista guardada de Complemento 11 dic (Sec. 2)."""
    now = now_iso()
    boot_date = today_iso()
    paso2_params = (
        (
            "unexhibited_amber_days",
            "30",
            "int",
            "Días sin exhibirse — umbral ámbar",
            "Propuesta inicial Sec. 2 (Complemento 11 dic): 30 a 59 días en almacén sin exhibirse (ámbar).",
            "días",
        ),
        (
            "unexhibited_red_days",
            "60",
            "int",
            "Días sin exhibirse — umbral rojo",
            "Propuesta inicial Sec. 2 (Complemento 11 dic): 60 días o más en almacén sin exhibirse (rojo).",
            "días",
        ),
        (
            "floor_counter_boot_date",
            boot_date,
            "str",
            "Fecha de arranque del contador sin exhibirse",
            "Fecha a partir de la cual se cuentan días en almacén sin exhibirse para productos sin historia previa.",
            "fecha",
        ),
    )
    for pkey, pval, ptype, plabel, pdesc, punit in paso2_params:
        conn.execute(
            """
            INSERT OR IGNORE INTO parameters (
                param_key, scope_type, scope_value, value_text, value_type,
                label, description, unit, editable_by, updated_by, updated_at
            ) VALUES (?, 'global', '*', ?, ?, ?, ?, ?, 'direccion', 'sistema', ?)
            """,
            (pkey, pval, ptype, plabel, pdesc, punit, now),
        )

    # Vista guardada "Sin exhibir" (filtrada a `days_without_display IS NOT NULL`, ordenada DESC).
    # En BDs ya pobladas de vistas (`COUNT(*) > 0`) la inserta de forma idempotente; en BDs vírgenes
    # `bootstrap_structural_data` la crea junto con las 5 vistas base sin interferir con `seed_data.py`.
    total_sv = int(conn.execute("SELECT COUNT(*) FROM saved_views").fetchone()[0])
    if total_sv > 0:
        existing_sv = conn.execute(
            "SELECT 1 FROM saved_views WHERE LOWER(name) = 'sin exhibir' LIMIT 1"
        ).fetchone()
        if not existing_sv:
            cfg = {
                "blocks": ["producto", "exhibicion", "inventario"],
                "filters": {"unexhibited_only": True},
                "sort_by": "days_without_display",
                "sort_dir": "desc",
            }
            conn.execute(
                """
                INSERT INTO saved_views (name, owner_user_id, role_scope, is_default, config_json, created_at, updated_at)
                VALUES ('Sin exhibir', NULL, NULL, 0, ?, ?, ?)
                """,
                (json.dumps(cfg, ensure_ascii=False), now, now),
            )


def _migrate_purchase_sessions_schema(conn: sqlite3.Connection) -> None:
    """Migra de forma idempotente tablas existentes para Sesión de Compra por Categoría."""
    # 1. Extender `purchase_orders` con columnas de entorno, ventana de corte y trazabilidad
    po_cols = {r[1] for r in conn.execute("PRAGMA table_info(purchase_orders);").fetchall()}
    for cname, cdef in (
        ("po_origin_env", "TEXT NOT NULL DEFAULT 'sandbox'"),
        ("cut_window_until", "TEXT"),
        ("confirmed_at", "TEXT"),
        ("session_id", "INTEGER"),
        ("category", "TEXT NOT NULL DEFAULT ''"),
    ):
        if po_cols and cname not in po_cols:
            conn.execute(f"ALTER TABLE purchase_orders ADD COLUMN {cname} {cdef};")

    # 2. Reconstruir `purchase_order_history` si el CHECK aún no incluye 'merged'/'confirmed'
    poh_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='purchase_order_history'"
    ).fetchone()
    poh_ddl = str(poh_row[0] or "") if poh_row else ""
    if poh_ddl and "merged" not in poh_ddl:
        if conn.in_transaction:
            conn.commit()
        conn.execute("PRAGMA foreign_keys = OFF;")
        try:
            conn.execute("DROP TABLE IF EXISTS purchase_order_history__ps_new;")
            conn.execute(
                """
                CREATE TABLE purchase_order_history__ps_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    po_id INTEGER NOT NULL REFERENCES purchase_orders(id),
                    event_type TEXT NOT NULL CHECK (
                        event_type IN ('created', 'date_change', 'contact_comment', 'cancel', 'request_date', 'merged', 'confirmed')
                    ),
                    old_promised_date TEXT,
                    new_promised_date TEXT,
                    comment TEXT NOT NULL DEFAULT '',
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                INSERT INTO purchase_order_history__ps_new (
                    id, po_id, event_type, old_promised_date, new_promised_date,
                    comment, created_by, created_at
                )
                SELECT id, po_id, event_type, old_promised_date, new_promised_date,
                       comment, created_by, created_at
                FROM purchase_order_history;
                """
            )
            conn.execute("DROP TABLE purchase_order_history;")
            conn.execute("ALTER TABLE purchase_order_history__ps_new RENAME TO purchase_order_history;")
            conn.commit()
        finally:
            conn.execute("PRAGMA foreign_keys = ON;")

    # 3. Reconstruir `order_proposals` si el CHECK aún no incluye 'devuelto'
    op_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='order_proposals'"
    ).fetchone()
    op_ddl = str(op_row[0] or "") if op_row else ""
    if op_ddl and "devuelto" not in op_ddl:
        if conn.in_transaction:
            conn.commit()
        conn.execute("PRAGMA foreign_keys = OFF;")
        try:
            op_cols = {r[1] for r in conn.execute("PRAGMA table_info(order_proposals);").fetchall()}
            conn.execute("DROP TABLE IF EXISTS order_proposals__ps_new;")
            conn.execute(
                """
                CREATE TABLE order_proposals__ps_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cycle_name TEXT NOT NULL,
                    category TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'borrador'
                        CHECK (status IN ('borrador', 'enviado', 'devuelto', 'aprobado', 'parcial', 'rechazado', 'creado_en_odoo')),
                    submitted_by TEXT,
                    submitted_at TEXT,
                    decided_by TEXT,
                    decided_at TEXT,
                    on_behalf_of TEXT,
                    decision_reason TEXT NOT NULL DEFAULT '',
                    total_cost_landed REAL NOT NULL DEFAULT 0.0,
                    total_cbm REAL NOT NULL DEFAULT 0.0,
                    out_of_budget_lines_count INTEGER NOT NULL DEFAULT 0,
                    session_id INTEGER,
                    merge_target_po_id INTEGER REFERENCES purchase_orders(id),
                    return_comment TEXT NOT NULL DEFAULT '',
                    returned_by TEXT,
                    returned_at TEXT,
                    budget_override_by TEXT,
                    budget_override_reason TEXT NOT NULL DEFAULT '',
                    idempotency_key TEXT,
                    created_at TEXT NOT NULL
                );
                """
            )
            def _c(name: str, fallback: str) -> str:
                return name if name in op_cols else fallback
            conn.execute(
                f"""
                INSERT INTO order_proposals__ps_new (
                    id, cycle_name, category, status, submitted_by, submitted_at,
                    decided_by, decided_at, on_behalf_of, decision_reason,
                    total_cost_landed, total_cbm, out_of_budget_lines_count,
                    session_id, merge_target_po_id, return_comment, returned_by, returned_at,
                    budget_override_by, budget_override_reason, idempotency_key, created_at
                )
                SELECT id, cycle_name, category, status, submitted_by, submitted_at,
                       decided_by, decided_at, on_behalf_of, decision_reason,
                       total_cost_landed, total_cbm, out_of_budget_lines_count,
                       {_c('session_id', 'NULL')}, {_c('merge_target_po_id', 'NULL')},
                       {_c('return_comment', "''")}, {_c('returned_by', 'NULL')}, {_c('returned_at', 'NULL')},
                       {_c('budget_override_by', 'NULL')}, {_c('budget_override_reason', "''")},
                       {_c('idempotency_key', 'NULL')}, created_at
                FROM order_proposals;
                """
            )
            conn.execute("DROP TABLE order_proposals;")
            conn.execute("ALTER TABLE order_proposals__ps_new RENAME TO order_proposals;")
            conn.commit()
        finally:
            conn.execute("PRAGMA foreign_keys = ON;")
    else:
        op_cols = {r[1] for r in conn.execute("PRAGMA table_info(order_proposals);").fetchall()}
        for cname, cdef in (
            ("session_id", "INTEGER"),
            ("merge_target_po_id", "INTEGER REFERENCES purchase_orders(id)"),
            ("return_comment", "TEXT NOT NULL DEFAULT ''"),
            ("returned_by", "TEXT"),
            ("returned_at", "TEXT"),
            ("budget_override_by", "TEXT"),
            ("budget_override_reason", "TEXT NOT NULL DEFAULT ''"),
            ("idempotency_key", "TEXT"),
        ):
            if op_cols and cname not in op_cols:
                conn.execute(f"ALTER TABLE order_proposals ADD COLUMN {cname} {cdef};")

    # 4. Reconstruir `order_proposal_lines` si el CHECK aún no incluye 'devuelta'
    opl_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='order_proposal_lines'"
    ).fetchone()
    opl_ddl = str(opl_row[0] or "") if opl_row else ""
    if opl_ddl and "devuelta" not in opl_ddl:
        if conn.in_transaction:
            conn.commit()
        conn.execute("PRAGMA foreign_keys = OFF;")
        try:
            opl_cols = {r[1] for r in conn.execute("PRAGMA table_info(order_proposal_lines);").fetchall()}
            conn.execute("DROP TABLE IF EXISTS order_proposal_lines__ps_new;")
            conn.execute(
                """
                CREATE TABLE order_proposal_lines__ps_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    proposal_id INTEGER NOT NULL REFERENCES order_proposals(id),
                    product_id INTEGER NOT NULL REFERENCES products(id),
                    supplier_id INTEGER NOT NULL REFERENCES suppliers(id),
                    suggested_qty REAL NOT NULL DEFAULT 0.0,
                    requested_qty REAL NOT NULL DEFAULT 0.0,
                    approved_qty REAL,
                    unit_cost REAL NOT NULL DEFAULT 0.0,
                    unit_cost_with_iva REAL NOT NULL DEFAULT 0.0,
                    iva_rate_applied REAL NOT NULL DEFAULT 0.16,
                    landed_unit_cost REAL NOT NULL DEFAULT 0.0,
                    cbm_total REAL NOT NULL DEFAULT 0.0,
                    is_exhibition_line INTEGER NOT NULL DEFAULT 0,
                    target_store_id INTEGER REFERENCES stores(id),
                    exit_product_id INTEGER REFERENCES products(id),
                    is_out_of_budget INTEGER NOT NULL DEFAULT 0,
                    line_status TEXT NOT NULL DEFAULT 'pendiente'
                        CHECK (line_status IN ('pendiente', 'aprobada', 'ajustada', 'rechazada', 'devuelta', 'creada_en_odoo')),
                    line_reason TEXT NOT NULL DEFAULT '',
                    edited_by TEXT,
                    edited_at TEXT,
                    session_line_id INTEGER,
                    po_id INTEGER REFERENCES purchase_orders(id),
                    po_line_id INTEGER REFERENCES purchase_order_lines(id),
                    odoo_rfq_ref TEXT
                );
                """
            )
            def _cl(name: str, fallback: str) -> str:
                return name if name in opl_cols else fallback
            conn.execute(
                f"""
                INSERT INTO order_proposal_lines__ps_new (
                    id, proposal_id, product_id, supplier_id, suggested_qty, requested_qty,
                    approved_qty, unit_cost, unit_cost_with_iva, iva_rate_applied,
                    landed_unit_cost, cbm_total, is_exhibition_line, target_store_id,
                    exit_product_id, is_out_of_budget, line_status, line_reason,
                    edited_by, edited_at, session_line_id, po_id, po_line_id, odoo_rfq_ref
                )
                SELECT id, proposal_id, product_id, supplier_id, suggested_qty, requested_qty,
                       approved_qty, unit_cost, {_cl('unit_cost_with_iva', 'ROUND(unit_cost * 1.16, 2)')},
                       {_cl('iva_rate_applied', '0.16')},
                       landed_unit_cost, cbm_total, is_exhibition_line, target_store_id,
                       exit_product_id, is_out_of_budget, line_status, line_reason,
                       edited_by, edited_at, {_cl('session_line_id', 'NULL')},
                       {_cl('po_id', 'NULL')}, {_cl('po_line_id', 'NULL')}, odoo_rfq_ref
                FROM order_proposal_lines;
                """
            )
            conn.execute("DROP TABLE order_proposal_lines;")
            conn.execute("ALTER TABLE order_proposal_lines__ps_new RENAME TO order_proposal_lines;")
            conn.execute("CREATE INDEX IF NOT EXISTS ix_proposal_lines_prop ON order_proposal_lines(proposal_id);")
            conn.commit()
        finally:
            conn.execute("PRAGMA foreign_keys = ON;")
    else:
        opl_cols = {r[1] for r in conn.execute("PRAGMA table_info(order_proposal_lines);").fetchall()}
        for cname, cdef in (
            ("unit_cost_with_iva", "REAL NOT NULL DEFAULT 0.0"),
            ("iva_rate_applied", "REAL NOT NULL DEFAULT 0.16"),
            ("session_line_id", "INTEGER"),
            ("po_id", "INTEGER REFERENCES purchase_orders(id)"),
            ("po_line_id", "INTEGER REFERENCES purchase_order_lines(id)"),
        ):
            if opl_cols and cname not in opl_cols:
                conn.execute(f"ALTER TABLE order_proposal_lines ADD COLUMN {cname} {cdef};")

    # 5. Índices únicos de concurrencia para sesiones abiertas e idempotencia
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ux_ps_open_weekly_category
        ON purchase_sessions(category)
        WHERE kind = 'semanal' AND status = 'abierta' AND category IS NOT NULL;
        """
    )
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ux_op_idempotency_key
        ON order_proposals(idempotency_key)
        WHERE idempotency_key IS NOT NULL;
        """
    )

    # 6. Preparación segura para integración Odoo 19 (ID de partner y cola idempotente outbox)
    sup_cols = {r[1] for r in conn.execute("PRAGMA table_info(suppliers);").fetchall()}
    if sup_cols and "odoo_partner_id" not in sup_cols:
        conn.execute("ALTER TABLE suppliers ADD COLUMN odoo_partner_id INTEGER;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS odoo_outbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            idempotency_key TEXT NOT NULL UNIQUE,
            operation TEXT NOT NULL,
            po_id INTEGER REFERENCES purchase_orders(id),
            proposal_id INTEGER REFERENCES order_proposals(id),
            supplier_id INTEGER REFERENCES suppliers(id),
            payload_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'sandbox_local'
                CHECK (status IN ('sandbox_local', 'pending_sync', 'synced', 'error')),
            odoo_external_id TEXT,
            last_error TEXT NOT NULL DEFAULT '',
            created_by TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_odoo_outbox_status ON odoo_outbox(status, created_at DESC);"
    )


def _migrate_purchase_sessions_permissions(conn: sqlite3.Connection) -> None:
    """Agrega de forma idempotente las acciones de Sesión de Compra en `role_permissions`."""
    role_actions = {
        "direccion": (
            "import_basket_close",
            "po_confirm",
            "proposal_merge_po",
            "proposal_return",
            "purchase_budget_override",
            "purchase_session_manage",
        ),
        "compras": (
            "import_basket_close",
            "po_confirm",
            "purchase_session_manage",
        ),
    }
    now = now_iso()
    for role_name, req_actions in role_actions.items():
        row = conn.execute(
            "SELECT capabilities_json FROM role_permissions WHERE role = ?",
            (role_name,),
        ).fetchone()
        if not row:
            continue
        try:
            caps = json.loads(row["capabilities_json"] or "{}")
        except Exception:
            caps = {}
        if not isinstance(caps, dict):
            caps = {}
        actions = list(caps.get("actions") or [])
        changed = False
        for act in req_actions:
            if act not in actions:
                actions.append(act)
                changed = True
        if changed:
            caps["actions"] = sorted(set(actions))
            conn.execute(
                "UPDATE role_permissions SET capabilities_json = ?, updated_at = ? WHERE role = ?",
                (json.dumps(caps, ensure_ascii=False), now, role_name),
            )


def _legacy_status_to_creata_category_sql_row(row: sqlite3.Row) -> str:
    """Equivalencia determinista DOC 4 Sec. 4 para backfill idempotente de `products.creata_category`."""
    st = (row["status"] or "").strip()
    if st == "Baja":
        return "ARCHIVADO"
    if st in ("Rezagado", "Outlet", "Sustituto"):
        return "DESCON"
    if row["is_top_manual"] is not None and int(row["is_top_manual"] or 0) == 1:
        return "TOP"
    if st == "Maestra":
        return "EXMAE"
    if st == "Complemento":
        return "LINE"
    if st in ("Candidato", "Prueba"):
        return "NEW"
    if st == "Bajo pedido":
        if row["base_product_id"] is not None:
            return "SPEC"
        name_l = (row["name"] or "").lower()
        cat_l = (row["category"] or "").lower()
        if "proyecto" in cat_l or "proyecto" in name_l:
            return "PROJECT"
        if any(k in name_l for k in ("especial", "variante", "sobre medida")):
            return "SPEC"
        return "LINE"
    return "NEW"


def backfill_creata_categories(conn: sqlite3.Connection) -> int:
    """Rellena de forma idempotente `products.creata_category` donde aún sea NULL usando tabla Sec. 4 DOC 4."""
    rows = conn.execute(
        """
        SELECT id, status, is_top_manual, base_product_id, category, name
        FROM products
        WHERE creata_category IS NULL
        """
    ).fetchall()
    if not rows:
        return 0
    updates = [(_legacy_status_to_creata_category_sql_row(r), int(r["id"])) for r in rows]
    conn.executemany("UPDATE products SET creata_category = ? WHERE id = ?", updates)
    return len(updates)


def _migrate_creata_category_schema(conn: sqlite3.Connection) -> None:
    """Agrega de forma idempotente las columnas DOC 4 (Complemento 22 dic) en `products`, índices y backfill."""
    prod_cols = {row[1] for row in conn.execute("PRAGMA table_info(products);").fetchall()}
    if not prod_cols:
        return
    additions = (
        ("creata_category", "TEXT"),
        ("proposed_category", "TEXT"),
        ("proposed_category_reason", "TEXT NOT NULL DEFAULT ''"),
        ("proposed_category_at", "TEXT"),
        ("proposed_category_status", "TEXT NOT NULL DEFAULT ''"),
        ("proposed_category_rejected_month", "TEXT"),
        ("category_pinned", "INTEGER NOT NULL DEFAULT 0"),
        ("category_pin_reason", "TEXT NOT NULL DEFAULT ''"),
        ("category_review_date", "TEXT"),
        ("base_product_id", "INTEGER REFERENCES products(id)"),
        ("category_last_changed_at", "TEXT"),
        ("supplier_discontinued", "INTEGER NOT NULL DEFAULT 0"),
        ("kit_component", "TEXT"),
        ("kit_size", "TEXT"),
    )
    for cname, cdef in additions:
        if cname not in prod_cols:
            conn.execute(f"ALTER TABLE products ADD COLUMN {cname} {cdef};")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_products_creata_cat ON products(creata_category);")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_products_base_prod ON products(base_product_id);")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_products_cat_review ON products(category_pinned, category_review_date);"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS ix_products_kit ON products(kit_component, kit_size);")
    backfill_creata_categories(conn)


def _migrate_creata_category_permissions(conn: sqlite3.Connection) -> None:
    """Agrega de forma idempotente campos y acciones DOC 4 en `role_permissions` para BDs existentes."""
    role_specs = {
        "direccion": {
            "fields": ("base_product_id", "category_pinned", "creata_category"),
            "actions": ("category_proposal_approve_top_exmae", "category_proposal_confirm"),
        },
        "gerente_comercial": {
            "fields": ("base_product_id", "category_pinned", "creata_category"),
            "actions": ("category_proposal_confirm",),
        },
    }
    now = now_iso()
    for role_name, req in role_specs.items():
        row = conn.execute(
            "SELECT capabilities_json FROM role_permissions WHERE role = ?",
            (role_name,),
        ).fetchone()
        if not row:
            continue
        try:
            caps = json.loads(row["capabilities_json"] or "{}")
        except Exception:
            caps = {}
        if not isinstance(caps, dict):
            caps = {}
        fields = list(caps.get("fields") or [])
        actions = list(caps.get("actions") or [])
        changed = False
        for fld in req["fields"]:
            if fld not in fields:
                fields.append(fld)
                changed = True
        for act in req["actions"]:
            if act not in actions:
                actions.append(act)
                changed = True
        if changed:
            caps["fields"] = sorted(set(fields))
            caps["actions"] = sorted(set(actions))
            conn.execute(
                "UPDATE role_permissions SET capabilities_json = ?, updated_at = ? WHERE role = ?",
                (json.dumps(caps, ensure_ascii=False), now, role_name),
            )


def init_db(db_path: Optional[str | Path] = None) -> Path:
    """Crea todas las tablas, índices y triggers inalterables de forma idempotente."""
    path = get_db_path(db_path)
    conn = get_connection(path, reuse=False)
    try:
        try:
            conn.execute("PRAGMA journal_mode = DELETE;")
            conn.execute("PRAGMA synchronous = NORMAL;")
        except sqlite3.OperationalError:
            pass
        conn.executescript(SCHEMA_SQL)
        # Migraciones seguras e idempotentes en `users` (sin tocar `audit_log` ni sus triggers)
        user_cols = {row[1] for row in conn.execute("PRAGMA table_info(users);").fetchall()}
        if "alt_email" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN alt_email TEXT;")
        if "must_change_password" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0;")
        if "custom_permissions_json" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN custom_permissions_json TEXT NOT NULL DEFAULT '{}';")
        if "tour_state_json" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN tour_state_json TEXT NOT NULL DEFAULT '{}';")
        if "session_version" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN session_version INTEGER NOT NULL DEFAULT 1;")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_users_lower_alt_email ON users(LOWER(alt_email));")

        # Migraciones seguras Paso 2 (`suppliers`, `sales_history`, `products`, `parameters`, `saved_views`)
        _migrate_suppliers_table(conn)
        _migrate_sales_history_table(conn)
        _migrate_products_paso2_columns(conn)
        _migrate_store_capacities_validation(conn)
        fde_cols = {row[1] for row in conn.execute("PRAGMA table_info(floor_display_events);").fetchall()}
        if fde_cols and "event_key" not in fde_cols:
            conn.execute("ALTER TABLE floor_display_events ADD COLUMN event_key TEXT;")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_floor_display_events_key ON floor_display_events(event_key) WHERE event_key IS NOT NULL;"
        )
        # Complemento 15 dic / Complemento 2: apertura/referencia en `stores`, bandera local en `products`, CEDIS revisión y campos Sec. 14
        st_cols = {row[1] for row in conn.execute("PRAGMA table_info(stores);").fetchall()}
        if st_cols and "opened_date" not in st_cols:
            conn.execute("ALTER TABLE stores ADD COLUMN opened_date TEXT;")
        if st_cols and "reference_store_id" not in st_cols:
            conn.execute("ALTER TABLE stores ADD COLUMN reference_store_id INTEGER REFERENCES stores(id);")
        if st_cols:
            pc_row = conn.execute("SELECT id FROM stores WHERE code = 'PC' LIMIT 1").fetchone()
            pc_id = int(pc_row["id"]) if pc_row else None
            conn.execute(
                "UPDATE stores SET opened_date = COALESCE(opened_date, '2020-01-01') WHERE code IN ('PC', 'COL', 'PLA')"
            )
            conn.execute(
                "UPDATE stores SET opened_date = COALESCE(opened_date, '2026-11-06') WHERE code = 'CC'"
            )
            if pc_id is not None:
                conn.execute(
                    "UPDATE stores SET reference_store_id = COALESCE(reference_store_id, ?) WHERE code = 'CC'",
                    (pc_id,),
                )
        pr_cols = {row[1] for row in conn.execute("PRAGMA table_info(products);").fetchall()}
        if pr_cols and "exhibited_and_sold_in_store" not in pr_cols:
            conn.execute("ALTER TABLE products ADD COLUMN exhibited_and_sold_in_store INTEGER;")
        _migrate_creata_category_schema(conn)
        _migrate_locations_and_exchanges_for_sec14(conn)
        _migrate_purchase_sessions_schema(conn)
        ensure_default_role_permissions(conn)
        _migrate_purchase_sessions_permissions(conn)
        _migrate_creata_category_permissions(conn)
        ensure_santiago_full_permissions(conn)
        ensure_paso2_defaults(conn)
        _enforce_temp_password_change_flag(conn)
        conn.commit()
    finally:
        conn.close()
    return path


def parse_param_value(value_text: str, value_type: str) -> Any:
    """Convierte el texto de un parámetro a su tipo nativo Python."""
    if value_type == "int":
        return int(float(value_text))
    if value_type == "float":
        return float(value_text)
    if value_type == "bool":
        return str(value_text).strip().lower() in ("1", "true", "si", "sí", "yes")
    if value_type == "json":
        return json.loads(value_text)
    return str(value_text)


def load_parameters_map(conn: sqlite3.Connection) -> Dict[str, Dict[str, Any]]:
    """Carga todos los parámetros organizados por clave y alcance.

    Estructura retornada:
        {
            "inventory_target_days": {
                "global": 60,
                "category": {"Salas": 75},
                "top_subcategory": {...},
                "supplier": {...},
                "meta": {"label": ..., "description": ..., "value_type": ..., "unit": ...}
            }
        }
    """
    rows = conn.execute("SELECT * FROM parameters ORDER BY param_key, scope_type, scope_value").fetchall()
    result: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        key = row["param_key"]
        entry = result.setdefault(
            key,
            {
                "global": None,
                "category": {},
                "top_subcategory": {},
                "supplier": {},
                "meta": {
                    "label": row["label"],
                    "description": row["description"],
                    "value_type": row["value_type"],
                    "unit": row["unit"],
                    "editable_by": row["editable_by"],
                },
            },
        )
        val = parse_param_value(row["value_text"], row["value_type"])
        scope_type = row["scope_type"]
        scope_value = row["scope_value"]
        if scope_type == "global":
            entry["global"] = val
            entry["meta"] = {
                "label": row["label"],
                "description": row["description"],
                "value_type": row["value_type"],
                "unit": row["unit"],
                "editable_by": row["editable_by"],
            }
        else:
            entry[scope_type][scope_value] = val
    return result


def get_param(
    params_map: Dict[str, Dict[str, Any]],
    key: str,
    *,
    category: Optional[str] = None,
    top_subcategory: Optional[str] = None,
    supplier: Optional[str] = None,
    default: Any = None,
) -> Any:
    """Resuelve un parámetro respetando Regla 17.11 (específico > categoría > global)."""
    entry = params_map.get(key)
    if not entry:
        return default
    if supplier and supplier in entry.get("supplier", {}):
        return entry["supplier"][supplier]
    if top_subcategory and top_subcategory in entry.get("top_subcategory", {}):
        return entry["top_subcategory"][top_subcategory]
    if category and category in entry.get("category", {}):
        return entry["category"][category]
    if entry.get("global") is not None:
        return entry["global"]
    return default


def set_param_value(
    conn: sqlite3.Connection,
    param_key: str,
    value: Any,
    *,
    scope_type: str = "global",
    scope_value: str = "*",
    updated_by: str = "sistema",
) -> Dict[str, Any]:
    """Actualiza el valor de un parámetro existente o crea un override por alcance."""
    existing = conn.execute(
        "SELECT * FROM parameters WHERE param_key = ? AND scope_type = ? AND scope_value = ?",
        (param_key, scope_type, scope_value),
    ).fetchone()
    if existing:
        value_type = existing["value_type"]
        old_val = existing["value_text"]
        new_text = json.dumps(value, ensure_ascii=False) if value_type == "json" else str(value)
        if value_type == "bool":
            new_text = "true" if parse_param_value(new_text, "bool") else "false"
        conn.execute(
            "UPDATE parameters SET value_text = ?, updated_by = ?, updated_at = ? WHERE id = ?",
            (new_text, updated_by, now_iso(), existing["id"]),
        )
        return {"id": existing["id"], "old_value": old_val, "new_value": new_text, "value_type": value_type}

    base = conn.execute(
        "SELECT * FROM parameters WHERE param_key = ? AND scope_type = 'global'",
        (param_key,),
    ).fetchone()
    if not base:
        raise ValueError(f"Parámetro desconocido: {param_key}")
    value_type = base["value_type"]
    new_text = json.dumps(value, ensure_ascii=False) if value_type == "json" else str(value)
    if value_type == "bool":
        new_text = "true" if parse_param_value(new_text, "bool") else "false"
    cur = conn.execute(
        """
        INSERT INTO parameters (
            param_key, scope_type, scope_value, value_text, value_type,
            label, description, unit, editable_by, updated_by, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            param_key,
            scope_type,
            scope_value,
            new_text,
            value_type,
            base["label"],
            base["description"],
            base["unit"],
            base["editable_by"],
            updated_by,
            now_iso(),
        ),
    )
    return {"id": cur.lastrowid, "old_value": base["value_text"], "new_value": new_text, "value_type": value_type}


def save_photo_index_snapshot(
    conn: sqlite3.Connection,
    rows: Iterable[Dict[str, Any]],
    updated_at: Optional[str] = None,
) -> int:
    """Reemplaza atómicamente los metadatos en `photo_index_cache` (0 bytes de imagen en disco)."""
    ts = (updated_at or now_iso()).strip() or now_iso()
    prepared: List[tuple] = []
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        source = str(raw.get("source") or "").strip()
        if not source:
            continue
        prepared.append(
            (
                source,
                str(raw.get("folder_tag") or "").strip(),
                str(raw.get("key_name") or "").strip(),
                str(raw.get("file_id") or "").strip(),
                str(raw.get("url") or "").strip(),
                str(raw.get("stem") or "").strip(),
                int(raw.get("width") or 0),
                int(raw.get("height") or 0),
                int(raw.get("file_size") or 0),
                str(raw.get("thumbnail_url") or "").strip(),
                1 if raw.get("is_finish") else 0,
                str(raw.get("updated_at") or ts).strip() or ts,
            )
        )

    outer_tx = conn.in_transaction
    conn.execute("SAVEPOINT sp_photo_index_snapshot")
    try:
        conn.execute("DELETE FROM photo_index_cache")
        if prepared:
            conn.executemany(
                """
                INSERT INTO photo_index_cache (
                    source, folder_tag, key_name, file_id, url, stem,
                    width, height, file_size, thumbnail_url, is_finish, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                prepared,
            )
        conn.execute("RELEASE SAVEPOINT sp_photo_index_snapshot")
        if not outer_tx:
            conn.commit()
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT sp_photo_index_snapshot")
        conn.execute("RELEASE SAVEPOINT sp_photo_index_snapshot")
        raise
    return len(prepared)


def load_photo_index_snapshot(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """Carga los metadatos persistidos en `photo_index_cache` (0 llamadas de red, 0 bytes de imagen)."""
    try:
        rows = conn.execute(
            """
            SELECT id, source, folder_tag, key_name, file_id, url, stem,
                   width, height, file_size, thumbnail_url, is_finish, updated_at
            FROM photo_index_cache
            ORDER BY id ASC
            """
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [dict(r) for r in rows]

