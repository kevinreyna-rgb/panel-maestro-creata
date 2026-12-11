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
            'cedis', 'store_floor', 'store_warehouse',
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

-- 6. Proveedores
CREATE TABLE IF NOT EXISTS suppliers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL UNIQUE,
    origin TEXT NOT NULL CHECK (origin IN ('nacional', 'importado')),
    currency TEXT NOT NULL DEFAULT 'MXN' CHECK (currency IN ('MXN', 'USD')),
    freight_days INTEGER,
    freight_pct REAL,
    payment_advance_pct REAL NOT NULL DEFAULT 50.0,
    payment_delivery_pct REAL NOT NULL DEFAULT 50.0,
    payment_credit_pct REAL NOT NULL DEFAULT 0.0,
    credit_days INTEGER NOT NULL DEFAULT 0,
    payment_trigger_event TEXT NOT NULL DEFAULT 'recepcion'
        CHECK (payment_trigger_event IN ('orden', 'embarque', 'recepcion')),
    measured_lead_time_days REAL,
    container_cbm_capacity REAL NOT NULL DEFAULT 68.0,
    certified_fields_json TEXT NOT NULL DEFAULT '{}',
    notes TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    CHECK (ROUND(payment_advance_pct + payment_delivery_pct + payment_credit_pct, 2) = 100.0)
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
        event_type IN ('created', 'date_change', 'contact_comment', 'cancel', 'request_date')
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

-- 15. Ventas históricas y recientes (sin IVA, solo lectura operativa)
CREATE TABLE IF NOT EXISTS sales_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sale_date TEXT NOT NULL,
    folio TEXT NOT NULL,
    product_id INTEGER NOT NULL REFERENCES products(id),
    sku TEXT NOT NULL,
    store_id INTEGER NOT NULL REFERENCES stores(id),
    units REAL NOT NULL,
    net_price_unit REAL NOT NULL,
    list_price_unit REAL NOT NULL,
    discount_pct REAL NOT NULL DEFAULT 0.0,
    discount_estimated INTEGER NOT NULL DEFAULT 0,
    unit_cost REAL NOT NULL DEFAULT 0.0,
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

-- 19. Pedidos propuestos (flujo 10.1)
CREATE TABLE IF NOT EXISTS order_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_name TEXT NOT NULL,
    category TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'borrador'
        CHECK (status IN ('borrador', 'enviado', 'aprobado', 'parcial', 'rechazado', 'creado_en_odoo')),
    submitted_by TEXT,
    submitted_at TEXT,
    decided_by TEXT,
    decided_at TEXT,
    on_behalf_of TEXT,
    decision_reason TEXT NOT NULL DEFAULT '',
    total_cost_landed REAL NOT NULL DEFAULT 0.0,
    total_cbm REAL NOT NULL DEFAULT 0.0,
    out_of_budget_lines_count INTEGER NOT NULL DEFAULT 0,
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
    landed_unit_cost REAL NOT NULL DEFAULT 0.0,
    cbm_total REAL NOT NULL DEFAULT 0.0,
    is_exhibition_line INTEGER NOT NULL DEFAULT 0,
    target_store_id INTEGER REFERENCES stores(id),
    exit_product_id INTEGER REFERENCES products(id),
    is_out_of_budget INTEGER NOT NULL DEFAULT 0,
    line_status TEXT NOT NULL DEFAULT 'pendiente'
        CHECK (line_status IN ('pendiente', 'aprobada', 'ajustada', 'rechazada', 'creada_en_odoo')),
    line_reason TEXT NOT NULL DEFAULT '',
    edited_by TEXT,
    edited_at TEXT,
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

-- 21. Solicitudes de intercambio de exhibición (flujo 10.3)
CREATE TABLE IF NOT EXISTS exchange_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    store_id INTEGER NOT NULL REFERENCES stores(id),
    cut_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'enviada'
        CHECK (status IN ('enviada', 'aprobada', 'programada', 'realizada', 'rechazada')),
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
    reason TEXT NOT NULL DEFAULT '',
    line_status TEXT NOT NULL DEFAULT 'pendiente'
        CHECK (line_status IN ('pendiente', 'aprobada', 'realizada', 'rechazada'))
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
"""


DEFAULT_ROLE_PERMISSIONS_SEED: Dict[str, Dict[str, Any]] = {
    "direccion": {
        "spaces": ["analisis", "configuracion", "inicio", "panel_maestro", "presupuesto", "promociones", "tiendas"],
        "capabilities": {
            "fields": [
                "comments",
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
                "import_excel",
                "po_cancel",
                "po_request_date",
                "product_create",
                "product_onboarding_approve",
                "proposal_decide",
                "proposal_submit",
                "store_capacity_edit",
            ],
            "can_access_panel": True,
            "hide_financials": False,
            "own_store_only": False,
        },
    },
    "compras": {
        "spaces": ["analisis", "configuracion", "inicio", "panel_maestro", "presupuesto", "promociones", "tiendas"],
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
                "import_excel",
                "po_cancel",
                "po_request_date",
                "product_create",
                "proposal_submit",
            ],
            "can_access_panel": True,
            "hide_financials": False,
            "own_store_only": False,
        },
    },
    "gerente_comercial": {
        "spaces": ["analisis", "configuracion", "inicio", "panel_maestro", "presupuesto", "promociones", "tiendas"],
        "capabilities": {
            "fields": [
                "allowed_cities_json",
                "allowed_formats_json",
                "characteristics_json",
                "comments",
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
                "discount_batch_apply",
                "discount_batch_cancel",
                "discount_batch_schedule",
                "exchange_approve",
                "exchange_submit",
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
        "spaces": ["inicio", "panel_maestro", "promociones", "tiendas"],
        "capabilities": {
            "fields": ["comments"],
            "actions": [
                "exchange_submit",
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
        "spaces": ["analisis", "configuracion", "inicio", "panel_maestro", "presupuesto", "promociones", "tiendas"],
        "capabilities": {
            "fields": ["comments"],
            "actions": ["store_move_floor"],
            "can_access_panel": True,
            "hide_financials": False,
            "own_store_only": False,
        },
    },
    "administrador": {
        "spaces": ["analisis", "configuracion", "inicio", "panel_maestro", "presupuesto", "promociones", "tiendas"],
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
        conn.execute("CREATE INDEX IF NOT EXISTS ix_users_lower_alt_email ON users(LOWER(alt_email));")
        ensure_default_role_permissions(conn)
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
