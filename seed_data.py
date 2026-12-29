"""Inicialización idempotente de datos realistas para el Panel Maestro CREATA.

Incluye:
- 4 tiendas CREATA (Puerto Cancún, Colosio, Playa, Casa Creata Bonampak) + CEDIS + ubicaciones.
- Capacidades iniciales exactas (Objetivo y Alcance p. 23).
- 8 usuarios cubriendo los 7 roles estrictos con contraseñas PBKDF2 documentadas.
- ~60 parámetros editables (Prompt Maestro Sec. 15, 16, 17 + Decisión D2).
- 8 proveedores nacionales e importados (Hangkai, G&C, ADS, Casa Aura, Millet, Bloqueart, Skanor, Kudu).
- 43 productos realistas:
  * 7 claves reales presentes en `ikerreyna3942-debug/MCP-REPOCITORIO/fotos/` (incluyendo `finish`).
  * Casos de referencia de Prompt Maestro Sec. 19 (Galardi, Kassia, Live, Portofino, Velta,
    Ova, Petunia, Mykonos, Lio, Kunn, sets/modulares, todos los estatus, órdenes vencidas <90d y >90d).
- 24 meses de ventas históricas con estacionalidad (nov ~1.80, sep ~0.71), picos por clasificar,
  co-ventas de sets y 95 días de `daily_snapshots` para habilitar Fase 3 y Análisis al arranque.
"""

from __future__ import annotations

import json
import random
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from db import get_connection, init_db, now_iso, today_iso
from security import hash_password, record_audit

# Credenciales de demostración/pruebas (solo para entorno sandbox local)
DEMO_USERS_CREDENTIALS: List[Dict[str, Any]] = [
    {
        "username": "direccion",
        "full_name": "Santiago Torres",
        "email": "direccion@creata.mx",
        "role": "direccion",
        "store_code": None,
        "password": "CreataDir2026!",
    },
    {
        "username": "compras",
        "full_name": "Mariana López",
        "email": "compras@creata.mx",
        "role": "compras",
        "store_code": None,
        "password": "CreataCom2026!",
    },
    {
        "username": "comercial",
        "full_name": "Valeria Mendoza",
        "email": "comercial@creata.mx",
        "role": "gerente_comercial",
        "store_code": None,
        "password": "CreataMkt2026!",
    },
    {
        "username": "tienda_pc",
        "full_name": "Carlos Herrera",
        "email": "puerto.cancun@creata.mx",
        "role": "gerente_tienda",
        "store_code": "PC",
        "password": "CreataPC2026!",
    },
    {
        "username": "tienda_col",
        "full_name": "Andrea Ruiz",
        "email": "colosio@creata.mx",
        "role": "gerente_tienda",
        "store_code": "COL",
        "password": "CreataCol2026!",
    },
    {
        "username": "almacen",
        "full_name": "Jorge Castillo",
        "email": "almacen@creata.mx",
        "role": "almacen",
        "store_code": None,
        "password": "CreataAlm2026!",
    },
    {
        "username": "admin",
        "full_name": "Laura Sánchez",
        "email": "admin@creata.mx",
        "role": "administrador",
        "store_code": None,
        "password": "CreataAdm2026!",
    },
    {
        "username": "asesor",
        "full_name": "Diego Morales",
        "email": "asesor@creata.mx",
        "role": "asesor_ventas",
        "store_code": "PC",
        "password": "CreataVen2026!",
    },
]

# Estacionalidad mensual calibrada (Nov ~1.80, Sep ~0.71 — PM Sec. 19)
MONTH_SEASONALITY: Dict[int, float] = {
    1: 0.92,
    2: 0.88,
    3: 0.98,
    4: 0.95,
    5: 1.05,
    6: 0.96,
    7: 0.94,
    8: 0.90,
    9: 0.71,
    10: 0.97,
    11: 1.80,
    12: 1.04,
}


def _date_offset(base: date, days: int) -> str:
    return (base + timedelta(days=days)).strftime("%Y-%m-%d")


def _seed_stores_and_locations(conn: sqlite3.Connection, now: str) -> Tuple[Dict[str, int], Dict[str, int]]:
    stores_spec = [
        ("PC", "Puerto Cancún", "Creata", "Cancún"),
        ("COL", "Colosio", "Living", "Cancún"),
        ("PLA", "Playa", "Living", "Playa del Carmen"),
        ("CC", "Casa Creata Bonampak", "Casa", "Cancún"),
    ]
    store_ids: Dict[str, int] = {}
    for code, name, fmt, city in stores_spec:
        conn.execute(
            "INSERT OR IGNORE INTO stores (code, name, format, city, active, created_at) VALUES (?, ?, ?, ?, 1, ?)",
            (code, name, fmt, city, now),
        )
        row = conn.execute("SELECT id FROM stores WHERE code = ?", (code,)).fetchone()
        store_ids[code] = int(row["id"])

    loc_specs = [
        ("CEDIS", "CEDIS Cancún", "cedis", None, 1),
        ("REZAGADOS", "Almacén Rezagados", "rezagados", None, 0),
        ("REPARACIONES", "Taller Reparaciones", "reparaciones", None, 0),
        ("OUTLET", "Almacén Outlet", "outlet", None, 0),
        ("INCOMPLETOS", "Almacén Incompletos", "incompletos", None, 0),
        ("GARANTIAS", "Garantías", "garantias", None, 0),
    ]
    for code, name, _, _ in stores_spec:
        sid = store_ids[code]
        loc_specs.append((f"{code}_PISO", f"Piso {name}", "store_floor", sid, 1))
        loc_specs.append((f"{code}_BOD", f"Bodega {name}", "store_warehouse", sid, 1))

    loc_ids: Dict[str, int] = {}
    for code, name, ltype, sid, sellable in loc_specs:
        conn.execute(
            """
            INSERT OR IGNORE INTO locations (code, name, location_type, store_id, is_sellable, active)
            VALUES (?, ?, ?, ?, ?, 1)
            """,
            (code, name, ltype, sid, sellable),
        )
        row = conn.execute("SELECT id FROM locations WHERE code = ?", (code,)).fetchone()
        loc_ids[code] = int(row["id"])

    # Capacidades iniciales exactas de Objetivo y Alcance p. 23
    capacities = {
        "Comedores": {"PC": 84, "PLA": 97, "COL": 133, "CC": 62},
        "Salas": {"PC": 43, "PLA": 33, "COL": 70, "CC": 52},
        "Exterior": {"PC": 39, "PLA": 26, "COL": 40, "CC": 59},
        "Lámparas": {"PC": 36, "PLA": 31, "COL": 34, "CC": 59},
        "Auxiliares": {"PC": 32, "PLA": 54, "COL": 37, "CC": 23},
        "Recámaras": {"PC": 34, "PLA": 29, "COL": 53, "CC": 27},
        "Mesas de sala": {"PC": 25, "PLA": 23, "COL": 42, "CC": 22},
        "Tapetes": {"PC": 29, "PLA": 9, "COL": 45, "CC": 4},
        "Cuadros": {"PC": 31, "PLA": 9, "COL": 34, "CC": 8},
        "Espejos": {"PC": 14, "PLA": 5, "COL": 15, "CC": 13},
    }
    for cat, per_store in capacities.items():
        for scode, cap in per_store.items():
            conn.execute(
                """
                INSERT OR IGNORE INTO store_capacities (store_id, category, capacity_pieces, updated_by, updated_at)
                VALUES (?, ?, ?, 'sistema', ?)
                """,
                (store_ids[scode], cat, cap, now),
            )

    return store_ids, loc_ids


def _seed_users_and_delegates(conn: sqlite3.Connection, store_ids: Dict[str, int], now: str, base_dt: date) -> Dict[str, int]:
    user_ids: Dict[str, int] = {}
    for u in DEMO_USERS_CREDENTIALS:
        sid = store_ids.get(u["store_code"]) if u["store_code"] else None
        conn.execute(
            """
            INSERT OR IGNORE INTO users (username, full_name, email, role, store_id, password_hash, active, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (
                u["username"],
                u["full_name"],
                u["email"],
                u["role"],
                sid,
                hash_password(u["password"]),
                now,
            ),
        )
        row = conn.execute("SELECT id FROM users WHERE username = ?", (u["username"],)).fetchone()
        user_ids[u["username"]] = int(row["id"])

    # Registro de ejemplo futuro (no activo hoy para no alterar RBAC por defecto en pruebas)
    existing_del = conn.execute("SELECT COUNT(*) AS c FROM approval_delegates").fetchone()["c"]
    if existing_del == 0:
        conn.execute(
            """
            INSERT INTO approval_delegates (
                delegator_user_id, delegate_user_id, scope_role,
                start_date, end_date, active, reason, created_by, created_at
            ) VALUES (?, ?, 'gerente_comercial', ?, ?, 1, ?, 'comercial', ?)
            """,
            (
                user_ids["comercial"],
                user_ids["direccion"],
                _date_offset(base_dt, 30),
                _date_offset(base_dt, 40),
                "Suplencia programada por viaje a feria internacional",
                now,
            ),
        )
    return user_ids


def _seed_parameters(conn: sqlite3.Connection, now: str) -> None:
    """Inserta los ~60 parámetros editables de Prompt Maestro Sec. 15, 16, 17 y D2."""
    params: List[Tuple[str, str, str, str, str, str, str, str]] = [
        # (param_key, scope_type, scope_value, value_text, value_type, label, description, unit)
        ("inventory_target_days", "global", "*", "60", "int", "Inventario objetivo", "Días totales objetivo de inventario (30 de venta entre pedidos + 30 de seguridad).", "días"),
        ("cycle_days_between_orders", "global", "*", "30", "int", "Días entre pedidos", "Periodo de venta cubierto entre un ciclo de compra y el siguiente.", "días"),
        ("safety_stock_days", "global", "*", "30", "int", "Días de seguridad", "Colchón de inventario de seguridad incluido en el inventario objetivo.", "días"),
        ("days_per_month", "global", "*", "30", "int", "Días por mes (cálculo interno)", "Divisor interno para convertir venta mensual a tasa diaria de cálculo.", "días"),
        ("overstock_days", "global", "*", "120", "int", "Umbral de sobrestock", "Cobertura física mayor a este número de días marca sobrestock y detiene compras.", "días"),
        ("rezagado_candidate_days", "global", "*", "100", "int", "Candidato a rezagado", "Días acumulados en piso sin venta para sugerir pasar a Rezagado.", "días"),
        ("baja_suggestion_days", "global", "*", "150", "int", "Sugerencia de baja", "Días acumulados en piso sin venta para sugerir Baja.", "días"),
        ("base_discount_pct", "global", "*", "20.0", "float", "Descuento base", "Descuento estándar inicial para productos con rotación sana.", "%"),
        ("base_discount_max_pct", "global", "*", "25.0", "float", "Tope de descuento base", "Descuento máximo considerado venta a descuento base (≤ 25%).", "%"),
        ("maestra_max_discount_pct", "global", "*", "35.0", "float", "Descuento máximo en exhibición maestra", "Tope máximo de descuento permitido en estatus Maestra.", "%"),
        ("maestra_min_margin_pct", "global", "*", "35.0", "float", "Margen mínimo en exhibición maestra", "Piso de margen sobre costo de proveedor sin IVA para estatus Maestra.", "%"),
        ("aggressive_discount_min_pct", "global", "*", "35.0", "float", "Venta a descuento agresivo", "Descuento igual o superior a este umbral se clasifica como descuento agresivo.", "%"),
        ("discount_ladder_steps", "global", "*", "[20, 25, 30, 35, 40, 45, 50, 55, 60]", "json", "Escalera de descuentos", "Escalones válidos de descuento permitidos por política comercial.", "%"),
        ("rezagado_step1_pct", "global", "*", "30.0", "float", "Reloj de rezagados / DESCON — escalón 1", "Descuento inicial del ciclo DESCON / reloj de rezagados (días 0 a 13).", "%"),
        ("rezagado_step1_days", "global", "*", "14", "int", "Reloj de rezagados — días por escalón", "Días de permanencia antes de subir 5 puntos en el reloj de rezagados.", "días"),
        ("rezagado_step2_pct", "global", "*", "45.0", "float", "Reloj de rezagados — escalón 2", "Descuento del reloj de rezagados del día 14 al 27.", "%"),
        ("rezagado_step2_days", "global", "*", "28", "int", "Reloj de rezagados — inicio escalón 3", "Día a partir del cual aplica el tope de 50% en el reloj de rezagados.", "días"),
        ("rezagado_step3_pct", "global", "*", "50.0", "float", "Reloj de rezagados — tope", "Descuento tope en Rezagado antes de sugerir paso a Outlet.", "%"),
        ("outlet_step1_pct", "global", "*", "55.0", "float", "Descuento Outlet escalón 1", "Primer escalón de liquidación en Outlet.", "%"),
        ("outlet_step2_pct", "global", "*", "60.0", "float", "Descuento Outlet escalón 2", "Segundo escalón de liquidación en Outlet.", "%"),
        ("trial_duration_days", "global", "*", "60", "int", "Duración de prueba", "Días contados desde primera exhibición para evaluar un producto en Prueba.", "días"),
        ("trial_to_maestra_ratio_pct", "global", "*", "90.0", "float", "Paso de Prueba a Maestra", "Porcentaje mínimo del promedio de piezas por mes exhibido de su subcategoría de Top.", "%"),
        ("top_min_size", "global", "*", "2", "int", "Tamaño mínimo del Top", "Mínimo de modelos Top por subcategoría.", "modelos"),
        ("top_max_size", "global", "*", "8", "int", "Tamaño máximo del Top", "Máximo de modelos Top por subcategoría.", "modelos"),
        ("top_cumulative_units_pct", "global", "*", "60.0", "float", "Propuesta automática de Top", "Porcentaje acumulado de unidades limpias en la subcategoría para proponer Top.", "%"),
        ("top_min_monthly_units", "global", "*", "1.0", "float", "Venta mínima mensual para Top", "Unidades promedio al mes mínimas para ser candidato a Top.", "unidades/mes"),
        ("top_period_months", "global", "*", "12", "int", "Periodo del Top", "Meses de venta limpia usados para calcular el ranking de Top.", "meses"),
        ("sales_weight_3m", "global", "*", "0.50", "float", "Ponderación de venta — últimos 3 meses", "Peso asignado al promedio de los últimos 3 meses.", "proporción"),
        ("sales_weight_6m", "global", "*", "0.30", "float", "Ponderación de venta — últimos 6 meses", "Peso asignado al promedio de los últimos 6 meses.", "proporción"),
        ("sales_weight_12m", "global", "*", "0.20", "float", "Ponderación de venta — año anterior", "Peso asignado al mismo periodo del año anterior.", "proporción"),
        ("peak_folio_amount_mxn", "global", "*", "1000000.0", "float", "Pico por pedido — monto de folio", "Folio con monto sin IVA igual o mayor a este valor se detecta como pico.", "MXN"),
        ("peak_folio_units_general", "global", "*", "10", "int", "Pico por pedido — piezas general", "Número de piezas del mismo modelo en un folio para detectar pico.", "piezas"),
        ("peak_folio_units_chairs", "global", "*", "20", "int", "Pico por pedido — sillas y bancos", "Número de piezas del mismo modelo en sillas y bancos para detectar pico.", "piezas"),
        ("peak_month_multiplier", "global", "*", "2.5", "float", "Pico por mes", "Multiplicador sobre el promedio de 6 meses para detectar un mes atípico.", "veces"),
        ("expected_growth_pct", "global", "*", "10.0", "float", "Crecimiento esperado", "Porcentaje anual de crecimiento aplicado al pronóstico de presupuesto.", "%"),
        ("casa_creata_no_history_pct", "global", "*", "70.0", "float", "Casa Creata sin historia", "Porcentaje de la venta de Puerto Cancún usado para proyectar Casa Creata sin historia.", "%"),
        ("new_products_reserve_pct", "global", "*", "8.0", "float", "Reserva para productos nuevos", "Porcentaje de la compra anual reservado para novedades en dos ventanas post-feria.", "%"),
        ("new_products_fair_windows_months", "global", "*", "[3, 4, 9, 10]", "json", "Ventanas post-feria para novedades", "Meses del año en que está activa la reserva para productos nuevos.", "meses"),
        ("default_freight_pct_nacional", "global", "*", "13.0", "float", "Flete nacional por defecto", "Porcentaje sobre costo por defecto para proveedores nacionales.", "%"),
        ("default_freight_pct_importado", "global", "*", "55.0", "float", "Gastos de traída importado por defecto", "Porcentaje sobre costo por defecto (flete, aranceles y gestiones) para importados.", "%"),
        ("default_freight_days_nacional", "global", "*", "10", "int", "Días de flete nacional", "Días de flete por defecto para proveedores nacionales.", "días"),
        ("default_freight_days_importado", "global", "*", "45", "int", "Días de flete importado", "Días de flete por defecto para proveedores importados.", "días"),
        ("default_production_days", "global", "*", "35", "int", "Días de producción por defecto", "Valor por defecto cuando un producto no tiene días de producción certificados.", "días"),
        ("default_cbm_per_piece", "global", "*", "0.65", "float", "CBM por pieza por defecto", "Volumen en m³ usado cuando el producto no tiene CBM certificado.", "m³"),
        ("default_markup", "global", "*", "2.6", "float", "Markup objetivo", "Factor objetivo de precio de lista sobre costo sin IVA.", "x"),
        ("iva_rate", "global", "*", "0.16", "float", "Tasa de IVA histórica", "Tasa usada al importar archivos históricos con IVA para trabajar sin IVA.", "proporción"),
        ("promo_cycle_start_day", "global", "*", "26", "int", "Inicio del ciclo de promoción", "Día del mes en que inicia el ciclo promocional.", "día"),
        ("promo_cycle_end_day", "global", "*", "25", "int", "Cierre del ciclo de promoción", "Día del mes en que cierra el ciclo promocional.", "día"),
        ("exchange_cut_frequency_days", "global", "*", "7", "int", "Corte de intercambios", "Frecuencia en días del corte de intercambios de exhibición.", "días"),
        ("repair_alert_days", "global", "*", "30", "int", "Alerta de reparación", "Días máximos de una pieza en Reparaciones antes de alertar.", "días"),
        ("budget_period_offset_months", "global", "*", "[3, 4]", "json", "Periodo del presupuesto", "Meses posteriores al mes del pedido para proyectar llegadas y ventas.", "meses"),
        ("overdue_po_estimated_eta_days", "global", "*", "15", "int", "Orden vencida — llegada estimada", "Días desde hoy asignados como llegada estimada a una orden vencida activa.", "días"),
        # Decisión D2 confirmada por el usuario
        ("exclude_po_overdue_enabled", "global", "*", "true", "bool", "Excluir órdenes vencidas mayores al umbral", "Si está activo, las órdenes vencidas más del límite de días dejan de contar en Por llegar y Total para vender, pero se muestran en rojo con acciones.", "booleano"),
        ("exclude_po_overdue_days", "global", "*", "90", "int", "Orden vencida — límite de días (exclusión)", "Días de vencimiento a partir de los cuales la orden se marca como 'Orden vencida más de 90 días' y se excluye del inventario por llegar.", "días"),
        # Descuentos dinámicos y rotación
        ("dynamic_up_sales_ratio_pct", "global", "*", "70.0", "float", "Subir descuento dinámico — venta mínima", "Venta de los últimos 30 días menor a este porcentaje de la esperada dispara sugerencia de subir descuento.", "%"),
        ("dynamic_up_min_coverage_days", "global", "*", "120", "int", "Subir descuento dinámico — cobertura mínima", "Cobertura mayor a estos días requerida junto con venta baja para subir descuento.", "días"),
        ("dynamic_down_sales_ratio_pct", "global", "*", "130.0", "float", "Bajar descuento dinámico — venta alta", "Venta de los últimos 30 días mayor a este porcentaje de la esperada con cobertura menor al tiempo de entrega.", "%"),
        ("healthy_rotation_sales_ratio_pct", "global", "*", "70.0", "float", "Rotación sana — venta 90 días", "Venta de los últimos 90 días igual o mayor a este porcentaje de la esperada con cobertura ≤ 120 días.", "%"),
        ("store_surplus_transfer_days", "global", "*", "30", "int", "Excedente en bodega de tienda", "Una tienda tiene excedente transferible cuando su bodega supera estos días de venta propia.", "días"),
        ("min_floor_days_for_rate", "global", "*", "90", "int", "Días mínimos en piso para tasa", "Mínimo de días acumulados en piso para mostrar piezas por mes exhibido.", "días"),
        ("rotation_winner_percentile", "global", "*", "60.0", "float", "Etiqueta Ganador — percentil", "Percentil mínimo en piezas por mes exhibido dentro de la subcategoría de Top.", "percentil"),
        ("rotation_winner_base_share_pct", "global", "*", "70.0", "float", "Etiqueta Ganador — venta a descuento base", "Porcentaje mínimo de venta a descuento base para ser Ganador.", "%"),
        ("rotation_discount_driven_share_pct", "global", "*", "50.0", "float", "Etiqueta Rota con descuento — umbral", "Porcentaje mínimo de venta a descuento agresivo para marcar Rota con descuento.", "%"),
        ("rotation_slow_percentile", "global", "*", "30.0", "float", "Etiqueta Lento — percentil", "Percentil por debajo del cual el producto se clasifica como Lento.", "percentil"),
        ("sensitivity_high_pct", "global", "*", "30.0", "float", "Sensibilidad al precio Alta", "Incremento porcentual mínimo por cada 5 puntos de descuento para clasificar Alta.", "%"),
        ("sensitivity_medium_pct", "global", "*", "10.0", "float", "Sensibilidad al precio Media", "Incremento porcentual mínimo por cada 5 puntos de descuento para clasificar Media.", "%"),
        ("sensitivity_min_changes", "global", "*", "2", "int", "Cambios mínimos para sensibilidad", "Número mínimo de cambios de descuento observados en foto diaria.", "cambios"),
        ("container_full_cbm", "global", "*", "68.0", "float", "Capacidad de contenedor estándar", "Volumen de referencia en m³ para consolidación de proveedores importados.", "m³"),
        ("container_min_fill_pct", "global", "*", "80.0", "float", "Llenado mínimo de contenedor", "Porcentaje por debajo del cual se avisa que el pedido importado no completa contenedor.", "%"),
        ("simplified_min_max_categories", "global", "*", '["Tapetes", "Lámparas", "Cuadros", "Espejos", "Accesorios"]', "json", "Categorías con regla simplificada mín/máx", "Categorías de muchas claves y poco valor que operan con mínimo y máximo por clave.", "lista"),
        # Parámetro por categoría: "se vende desde tienda" (PM Sec. 16 p. 25)
        ("sell_from_store", "global", "*", "true", "bool", "Se vende desde tienda", "Si es Sí, el piso de tienda suma a Disponible hoy y al Total para vender. No en Salas, Comedores y Recámaras.", "booleano"),
        ("sell_from_store", "category", "Salas", "false", "bool", "Se vende desde tienda", "En Salas el cliente recibe desde CEDIS; el piso es exhibición.", "booleano"),
        ("sell_from_store", "category", "Comedores", "false", "bool", "Se vende desde tienda", "En Comedores el cliente recibe desde CEDIS; el piso es exhibición.", "booleano"),
        ("sell_from_store", "category", "Recámaras", "false", "bool", "Se vende desde tienda", "En Recámaras el cliente recibe desde CEDIS; el piso es exhibición.", "booleano"),
        ("sell_from_store", "category", "Exterior", "true", "bool", "Se vende desde tienda", "En Exterior la existencia en tienda sí se vende y suma al disponible.", "booleano"),
        ("sell_from_store", "category", "Auxiliares", "true", "bool", "Se vende desde tienda", "En Auxiliares la existencia en tienda sí se vende y suma al disponible.", "booleano"),
        ("sell_from_store", "category", "Mesas de sala", "true", "bool", "Se vende desde tienda", "En Mesas de sala la existencia en tienda sí se vende y suma al disponible.", "booleano"),
        ("sell_from_store", "category", "Lámparas", "true", "bool", "Se vende desde tienda", "En Lámparas la existencia en tienda sí se vende y suma al disponible.", "booleano"),
        ("sell_from_store", "category", "Tapetes", "true", "bool", "Se vende desde tienda", "En Tapetes la existencia en tienda sí se vende y suma al disponible.", "booleano"),
        ("sell_from_store", "category", "Cuadros", "true", "bool", "Se vende desde tienda", "En Cuadros la existencia en tienda sí se vende y suma al disponible.", "booleano"),
        ("sell_from_store", "category", "Espejos", "true", "bool", "Se vende desde tienda", "En Espejos la existencia en tienda sí se vende y suma al disponible.", "booleano"),
    ]

    for key, stype, sval, vtext, vtype, label, desc, unit in params:
        conn.execute(
            """
            INSERT OR IGNORE INTO parameters (
                param_key, scope_type, scope_value, value_text, value_type,
                label, description, unit, editable_by, updated_by, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'direccion', 'sistema', ?)
            """,
            (key, stype, sval, vtext, vtype, label, desc, unit, now),
        )


def _seed_taxonomy_and_suppliers(conn: sqlite3.Connection, now: str) -> Tuple[Dict[str, int], Dict[str, int]]:
    subcats = [
        ("Salas modulares", "Salas", 4),
        ("Sofás", "Salas", 4),
        ("Sillones", "Salas", 3),
        ("Sillas de comedor", "Comedores", 6),
        ("Mesas de comedor", "Comedores", 4),
        ("Camas y cabeceras", "Recámaras", 3),
        ("Burós", "Recámaras", 3),
        ("Buffets y credenzas", "Auxiliares", 3),
        ("Mesas de sala", "Mesas de sala", 3),
        ("Muebles de exterior", "Exterior", 3),
        ("Espejos", "Espejos", 2),
        ("Tapetes", "Tapetes", 2),
        ("Lámparas", "Lámparas", 2),
        ("Cuadros", "Cuadros", 2),
    ]
    subcat_ids: Dict[str, int] = {}
    for name, cat, size in subcats:
        conn.execute(
            """
            INSERT OR IGNORE INTO top_subcategories (name, category, top_size, auto_proposed_size, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (name, cat, size, size, now),
        )
        row = conn.execute("SELECT id FROM top_subcategories WHERE name = ?", (name,)).fetchone()
        subcat_ids[name] = int(row["id"])

    chars = [
        ("Madera parota", "Mueble fabricado en madera maciza de parota"),
        ("Madera roble", "Acabado o estructura en roble natural"),
        ("Tapizado lino", "Tapizado en tela de lino natural o mezcla"),
        ("Tapizado boucle", "Tapizado en tela bouclé de textura suave"),
        ("Modular configurable", "Compuesto por módulos combinables"),
        ("Estilo marino", "Paleta y líneas de estilo costero / marino"),
        ("Exterior intemperie", "Resistente a sol, salinidad y lluvia"),
        ("Base metálica", "Estructura o patas en acero/aluminio"),
        ("Mármol natural", "Cubierta de piedra o mármol natural"),
    ]
    for cname, cdesc in chars:
        conn.execute(
            """
            INSERT OR IGNORE INTO characteristics_catalog (name, description, active, created_by, created_at)
            VALUES (?, ?, 1, 'comercial', ?)
            """,
            (cname, cdesc, now),
        )

    suppliers_spec = [
        # code, name, origin, currency, freight_days, freight_pct, adv, deliv, cred, cred_days, trigger, measured_lt, cbm_cap, certified
        ("HANGKAI", "Hangkai Furniture", "importado", "USD", 45, 55.0, 30.0, 70.0, 0.0, 0, "embarque", 88.0, 68.0, {"freight_pct": True, "freight_days": True, "payment_terms": True}),
        ("GYC", "G&C Mobiliario", "nacional", "MXN", 10, 13.0, 50.0, 50.0, 0.0, 0, "recepcion", 42.0, 68.0, {"freight_pct": True, "freight_days": True, "payment_terms": True}),
        ("ADS", "ADS Diseño y Salas", "nacional", "MXN", 10, 13.0, 40.0, 30.0, 30.0, 30, "recepcion", 38.0, 68.0, {"freight_pct": True, "freight_days": True, "payment_terms": True}),
        ("CASA_AURA", "Casa Aura", "nacional", "MXN", 12, 13.0, 50.0, 0.0, 50.0, 30, "recepcion", 45.0, 68.0, {"freight_pct": True, "freight_days": True, "payment_terms": True}),
        ("MILLET", "Millet Muebles", "nacional", "MXN", 10, 13.0, 50.0, 50.0, 0.0, 0, "recepcion", 40.0, 68.0, {"freight_pct": True, "freight_days": True, "payment_terms": True}),
        ("BLOQUEART", "Bloqueart", "nacional", "MXN", 15, 13.0, 50.0, 50.0, 0.0, 0, "recepcion", 162.0, 68.0, {"freight_pct": True, "freight_days": True, "payment_terms": True}),
        ("SKANOR", "Skanor Industrias", "importado", "USD", 45, 55.0, 30.0, 40.0, 30.0, 30, "embarque", 92.0, 68.0, {"freight_pct": True, "freight_days": True, "payment_terms": True}),
        ("KUDU", "Kudu Decoración", "importado", "USD", 45, 55.0, 30.0, 70.0, 0.0, 0, "embarque", None, 68.0, {"freight_pct": False, "freight_days": False, "payment_terms": True}),
    ]
    sup_ids: Dict[str, int] = {}
    for s in suppliers_spec:
        conn.execute(
            """
            INSERT OR IGNORE INTO suppliers (
                code, name, origin, currency, freight_days, freight_pct,
                payment_advance_pct, payment_delivery_pct, payment_credit_pct,
                credit_days, payment_trigger_event, measured_lead_time_days,
                container_cbm_capacity, certified_fields_json, active, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (
                s[0], s[1], s[2], s[3], s[4], s[5], s[6], s[7], s[8],
                s[9], s[10], s[11], s[12], json.dumps(s[13], ensure_ascii=False), now,
            ),
        )
        row = conn.execute("SELECT id FROM suppliers WHERE code = ?", (s[0],)).fetchone()
        sup_ids[s[0]] = int(row["id"])

    return subcat_ids, sup_ids


def _seed_products(
    conn: sqlite3.Connection,
    subcat_ids: Dict[str, int],
    sup_ids: Dict[str, int],
    now: str,
    base_dt: date,
) -> Dict[str, int]:
    """Crea ~43 productos realistas (7 claves reales MCP-REPOCITORIO + casos PM Sec. 19)."""
    products_spec: List[Dict[str, Any]] = [
        # --- 7 CLAVES REALES DIRECTAS DE MCP-REPOCITORIO/fotos/ ---
        {
            "sku": "ARMMAT-MOD-UNIF",
            "photo_key": "armmat-mod-unif",
            "name": "Sala modular Mateo Unif",
            "dimensions": "310 x 195 x 82 cm",
            "category": "Salas",
            "catalog_subcategory": "Sala modular",
            "top_subcat": "Salas modulares",
            "model_name": "Mateo",
            "collection_name": "Mateo",
            "supplier": "ADS",
            "cost": 18500.0,
            "list_price": 49900.0,
            "cbm": 2.45,
            "production_days": 30,
            "min_order_qty": 2,
            "order_multiple": 1,
            "status": "Maestra",
            "formats": ["Creata", "Living", "Casa"],
            "cities": ["Todas"],
            "chars": ["Modular configurable", "Tapizado lino"],
            "is_modular": 1,
            "first_exhibition_date": _date_offset(base_dt, -260),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "ARMMAR-UNIF-3P2P",
            "photo_key": "armmar-unif-3p2p",
            "name": "Sala Marbella 3P-2P Unif",
            "dimensions": "230 x 96 x 84 cm",
            "category": "Salas",
            "catalog_subcategory": "Sofá 3-2",
            "top_subcat": "Sofás",
            "model_name": "Marbella",
            "collection_name": "Marbella",
            "supplier": "ADS",
            "cost": 16200.0,
            "list_price": 43800.0,
            "cbm": 2.10,
            "production_days": 28,
            "min_order_qty": 2,
            "order_multiple": 1,
            "status": "Maestra",
            "formats": ["Creata", "Living"],
            "cities": ["Todas"],
            "chars": ["Tapizado lino", "Estilo marino"],
            "first_exhibition_date": _date_offset(base_dt, -240),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "CVVSALAARIOF",
            "photo_key": "cvvsalaariof",
            "name": "Sala Arión Flotante",
            "dimensions": "295 x 180 x 80 cm",
            "category": "Salas",
            "catalog_subcategory": "Sala modular",
            "top_subcat": "Salas modulares",
            "model_name": "Arión",
            "collection_name": "Arión",
            "supplier": "GYC",
            "cost": 19200.0,
            "list_price": 51500.0,
            "cbm": 2.60,
            "production_days": 32,
            "min_order_qty": 1,
            "order_multiple": 1,
            "status": "Prueba",
            "formats": ["Creata", "Casa"],
            "cities": ["Cancún"],
            "chars": ["Modular configurable", "Tapizado boucle"],
            "is_modular": 1,
            "first_exhibition_date": _date_offset(base_dt, -45),
            "trial_start_date": _date_offset(base_dt, -45),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "CVVSALAARIOI",
            "photo_key": "cvvsalaarioi",
            "name": "Sala Arión Izquierda",
            "dimensions": "295 x 180 x 80 cm",
            "category": "Salas",
            "catalog_subcategory": "Sala modular",
            "top_subcat": "Salas modulares",
            "model_name": "Arión",
            "collection_name": "Arión",
            "supplier": "GYC",
            "cost": 19200.0,
            "list_price": 51500.0,
            "cbm": 2.60,
            "production_days": 32,
            "min_order_qty": 1,
            "order_multiple": 1,
            "status": "Complemento",
            "formats": ["Creata", "Living"],
            "cities": ["Todas"],
            "chars": ["Modular configurable", "Tapizado boucle"],
            "is_modular": 1,
            "first_exhibition_date": _date_offset(base_dt, -180),
            "current_discount_pct": 25.0,
        },
        {
            "sku": "CVVSALLEXPROL",
            "photo_key": "cvvsallexprol",
            "name": "Sala Lex Pro Lino",
            "dimensions": "255 x 100 x 82 cm",
            "category": "Salas",
            "catalog_subcategory": "Sofá",
            "top_subcat": "Sofás",
            "model_name": "Lex Pro",
            "collection_name": "Lex",
            "supplier": "GYC",
            "cost": 14800.0,
            "list_price": 38900.0,
            "cbm": 1.95,
            "production_days": 30,
            "min_order_qty": 1,
            "order_multiple": 1,
            "status": "Rezagado",
            "formats": ["Living"],
            "cities": ["Todas"],
            "chars": ["Tapizado lino"],
            "first_exhibition_date": _date_offset(base_dt, -310),
            "rezagado_start_date": _date_offset(base_dt, -16),  # Día 16 -> reloj 45%!
            "current_discount_pct": 40.0,
        },
        {
            "sku": "YO1PZURSA07RM",
            "photo_key": "yo1pzursa07rm",
            "name": "Sillón Zursa 1 Plaza Roble",
            "dimensions": "86 x 84 x 78 cm",
            "category": "Salas",
            "catalog_subcategory": "Sillón ocasional",
            "top_subcat": "Sillones",
            "model_name": "Zursa",
            "collection_name": "Zursa",
            "supplier": "MILLET",
            "cost": 5400.0,
            "list_price": 14900.0,
            "cbm": 0.62,
            "production_days": 25,
            "min_order_qty": 2,
            "order_multiple": 2,
            "status": "Maestra",
            "formats": ["Creata", "Living", "Casa"],
            "cities": ["Todas"],
            "chars": ["Madera roble", "Tapizado boucle"],
            "first_exhibition_date": _date_offset(base_dt, -290),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "YO3PZAMALUIV",
            "photo_key": "yo3pzamaluiv",
            "name": "Sofá Amalfi 3 Plazas Ivory",
            "dimensions": "238 x 98 x 80 cm",
            "category": "Salas",
            "catalog_subcategory": "Sofá 3 plazas",
            "top_subcat": "Sofás",
            "model_name": "Amalfi",
            "collection_name": "Amalfi",
            "supplier": "CASA_AURA",
            "cost": 15900.0,
            "list_price": 42500.0,
            "cbm": 1.88,
            "production_days": 30,
            "min_order_qty": 2,
            "order_multiple": 1,
            "status": "Maestra",
            "formats": ["Creata", "Casa"],
            "cities": ["Todas"],
            "chars": ["Tapizado lino", "Estilo marino"],
            "first_exhibition_date": _date_offset(base_dt, -270),
            "current_discount_pct": 20.0,
        },
        # --- CASOS DE REFERENCIA PROMPT MAESTRO SEC. 19 ---
        {
            "sku": "GALARDI-MOD-BEI",
            "photo_key": "cvvsallunbali",
            "name": "Sala modular Galardi Beige",
            "dimensions": "320 x 210 x 84 cm",
            "category": "Salas",
            "catalog_subcategory": "Sala modular",
            "top_subcat": "Salas modulares",
            "model_name": "Galardi",
            "collection_name": "Galardi",
            "supplier": "ADS",
            "cost": 21500.0,
            "list_price": 57900.0,
            "cbm": 2.85,
            "production_days": 35,
            "min_order_qty": 2,
            "order_multiple": 1,
            "status": "Maestra",
            "formats": ["Creata", "Living", "Casa"],
            "cities": ["Todas"],
            "is_top_manual": 1,
            "set_number": "SET-GAL-01",
            "set_role": "Módulo esquina + 2 plazas",
            "set_qty_per_set": 1,
            "is_modular": 1,
            "chars": ["Modular configurable", "Tapizado lino"],
            "first_exhibition_date": _date_offset(base_dt, -420),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "GALARDI-MOD-CHAISE",
            "photo_key": "cvvsallunbamu",
            "name": "Sala modular Galardi Chaise",
            "dimensions": "110 x 170 x 84 cm",
            "category": "Salas",
            "catalog_subcategory": "Módulo chaise",
            "top_subcat": "Salas modulares",
            "model_name": "Galardi",
            "collection_name": "Galardi",
            "supplier": "ADS",
            "cost": 9800.0,
            "list_price": 26500.0,
            "cbm": 1.25,
            "production_days": 35,
            "min_order_qty": 2,
            "order_multiple": 1,
            "status": "Maestra",
            "formats": ["Creata", "Living", "Casa"],
            "cities": ["Todas"],
            "set_number": "SET-GAL-01",
            "set_role": "Chaise",
            "set_qty_per_set": 1,
            "is_modular": 1,
            "chars": ["Modular configurable", "Tapizado lino"],
            "first_exhibition_date": _date_offset(base_dt, -420),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "KASSIA-MOD-GRIS",
            "photo_key": "cvvsalpiefpbu",
            "name": "Sala modular Kassia Gris",
            "dimensions": "305 x 190 x 82 cm",
            "category": "Salas",
            "catalog_subcategory": "Sala modular",
            "top_subcat": "Salas modulares",
            "model_name": "Kassia",
            "collection_name": "Kassia",
            "supplier": "HANGKAI",
            "cost": 17400.0,
            "list_price": 46900.0,
            "cbm": 2.50,
            "production_days": 40,
            "min_order_qty": 4,
            "order_multiple": 2,
            "status": "Maestra",
            "formats": ["Creata", "Living"],
            "cities": ["Todas"],
            "is_modular": 1,
            "chars": ["Modular configurable", "Tapizado boucle"],
            "first_exhibition_date": _date_offset(base_dt, -390),
            "current_discount_pct": 25.0,
        },
        # --- 8 SILLAS DE COMEDOR REFERENCIA PM SEC. 19 ---
        {
            "sku": "SILLA-PORTOFINO-ROB",
            "photo_key": "atxsilaurbkha",
            "name": "Silla de comedor Portofino Roble",
            "dimensions": "54 x 56 x 80 cm",
            "category": "Comedores",
            "catalog_subcategory": "Silla de comedor",
            "top_subcat": "Sillas de comedor",
            "model_name": "Portofino",
            "collection_name": "Portofino",
            "supplier": "SKANOR",
            "cost": 2150.0,
            "list_price": 6200.0,
            "cbm": 0.24,
            "production_days": 35,
            "min_order_qty": 12,
            "order_multiple": 6,
            "status": "Maestra",
            "formats": ["Creata", "Living", "Casa"],
            "cities": ["Todas"],
            "set_number": "SET-POR-01",
            "set_role": "Silla de comedor",
            "set_qty_per_set": 6,
            "chars": ["Madera roble", "Tapizado lino"],
            "first_exhibition_date": _date_offset(base_dt, -450),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "SILLA-VELTA-NOG",
            "photo_key": "atxsilsthpllb",
            "name": "Silla de comedor Velta Nogal",
            "dimensions": "52 x 55 x 79 cm",
            "category": "Comedores",
            "catalog_subcategory": "Silla de comedor",
            "top_subcat": "Sillas de comedor",
            "model_name": "Velta",
            "collection_name": "Velta",
            "supplier": "SKANOR",
            "cost": 1980.0,
            "list_price": 5600.0,
            "cbm": 0.22,
            "production_days": 35,
            "min_order_qty": 12,
            "order_multiple": 6,
            "status": "Maestra",
            "formats": ["Creata", "Living"],
            "cities": ["Todas"],
            "chars": ["Madera roble"],
            "first_exhibition_date": _date_offset(base_dt, -400),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "SILLA-LIVE-NEG",
            "photo_key": "mobsilcanromo",
            "name": "Silla de comedor Live Negro",
            "dimensions": "53 x 54 x 81 cm",
            "category": "Comedores",
            "catalog_subcategory": "Silla de comedor",
            "top_subcat": "Sillas de comedor",
            "model_name": "Live",
            "collection_name": "Live",
            "supplier": "HANGKAI",
            "cost": 1820.0,
            "list_price": 5200.0,
            "cbm": 0.21,
            "production_days": 35,
            "min_order_qty": 12,
            "order_multiple": 6,
            "status": "Maestra",
            "formats": ["Creata", "Living", "Casa"],
            "cities": ["Todas"],
            "chars": ["Base metálica"],
            "first_exhibition_date": _date_offset(base_dt, -410),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "SILLA-OVA-BEI",
            "photo_key": "mobsilnaisol",
            "name": "Silla de comedor Ova Beige",
            "dimensions": "55 x 56 x 78 cm",
            "category": "Comedores",
            "catalog_subcategory": "Silla de comedor",
            "top_subcat": "Sillas de comedor",
            "model_name": "Ova",
            "collection_name": "Ova",
            "supplier": "MILLET",
            "cost": 2250.0,
            "list_price": 6100.0,
            "cbm": 0.24,
            "production_days": 25,
            "min_order_qty": 8,
            "order_multiple": 4,
            "status": "Maestra",
            "formats": ["Creata", "Living"],
            "cities": ["Todas"],
            "chars": ["Tapizado boucle"],
            "first_exhibition_date": _date_offset(base_dt, -380),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "SILLA-PETUNIA-LIN",
            "photo_key": "atxsilaurbkha",
            "name": "Silla de comedor Petunia Lino",
            "dimensions": "54 x 55 x 80 cm",
            "category": "Comedores",
            "catalog_subcategory": "Silla de comedor",
            "top_subcat": "Sillas de comedor",
            "model_name": "Petunia",
            "collection_name": "Petunia",
            "supplier": "CASA_AURA",
            "cost": 2400.0,
            "list_price": 6350.0,
            "cbm": 0.25,
            "production_days": 28,
            "min_order_qty": 8,
            "order_multiple": 4,
            "status": "Maestra",
            "formats": ["Creata", "Casa"],
            "cities": ["Todas"],
            "chars": ["Tapizado lino"],
            "first_exhibition_date": _date_offset(base_dt, -350),
            "current_discount_pct": 25.0,
        },
        {
            "sku": "SILLA-MYKONOS-NAT",
            "photo_key": "mobsilcanromo",
            "name": "Silla de comedor Mykonos Natural",
            "dimensions": "55 x 57 x 81 cm",
            "category": "Comedores",
            "catalog_subcategory": "Silla de comedor",
            "top_subcat": "Sillas de comedor",
            "model_name": "Mykonos",
            "collection_name": "Mykonos",
            "supplier": "GYC",
            "cost": 2650.0,
            "list_price": 6800.0,
            "cbm": 0.26,
            "production_days": 30,
            "min_order_qty": 6,
            "order_multiple": 2,
            "status": "Maestra",
            "formats": ["Creata", "Casa"],
            "cities": ["Todas"],
            "chars": ["Estilo marino", "Madera parota"],
            "first_exhibition_date": _date_offset(base_dt, -330),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "SILLA-LIO-TER",
            "photo_key": "mobsilnaisol",
            "name": "Silla de comedor Lio Terracota",
            "dimensions": "52 x 53 x 79 cm",
            "category": "Comedores",
            "catalog_subcategory": "Silla de comedor",
            "top_subcat": "Sillas de comedor",
            "model_name": "Lio",
            "collection_name": "Lio",
            "supplier": "HANGKAI",
            "cost": 1750.0,
            "list_price": 4890.0,
            "cbm": 0.20,
            "production_days": 35,
            "min_order_qty": 12,
            "order_multiple": 6,
            "status": "Maestra",
            "formats": ["Living"],
            "cities": ["Todas"],
            "chars": ["Base metálica"],
            "first_exhibition_date": _date_offset(base_dt, -300),
            "current_discount_pct": 35.0,  # Rota con descuento -> excluido de Top
        },
        {
            "sku": "SILLA-KUNN-ENC",
            "photo_key": "atxsilsthpllb",
            "name": "Silla de comedor Kunn Encino",
            "dimensions": "54 x 55 x 80 cm",
            "category": "Comedores",
            "catalog_subcategory": "Silla de comedor",
            "top_subcat": "Sillas de comedor",
            "model_name": "Kunn Silla",
            "collection_name": "Kunn",
            "supplier": "MILLET",
            "cost": 2350.0,
            "list_price": 6400.0,
            "cbm": 0.24,
            "production_days": 28,
            "min_order_qty": 6,
            "order_multiple": 2,
            "status": "Maestra",
            "formats": ["Creata", "Living"],
            "cities": ["Todas"],
            "chars": ["Madera roble"],
            "first_exhibition_date": _date_offset(base_dt, -280),
            "current_discount_pct": 20.0,
        },
        # --- MESAS DE COMEDOR Y SETS ---
        {
            "sku": "ATXMDKUNROEN",
            "photo_key": "atxmdckunroen",
            "name": "Mesa de comedor Kunn Roble Encino",
            "dimensions": "220 x 105 x 76 cm",
            "category": "Comedores",
            "catalog_subcategory": "Mesa de comedor",
            "top_subcat": "Mesas de comedor",
            "model_name": "Kunn Mesa",
            "collection_name": "Kunn",
            "supplier": "MILLET",
            "cost": 12400.0,
            "list_price": 34500.0,
            "cbm": 0.95,
            "production_days": 30,
            "min_order_qty": 2,
            "order_multiple": 1,
            "status": "Maestra",
            "formats": ["Creata", "Living"],
            "cities": ["Todas"],
            "chars": ["Madera roble"],
            "first_exhibition_date": _date_offset(base_dt, -360),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "MESA-PORTOFINO-8P",
            "photo_key": "mobmesbar8prm",
            "name": "Mesa de comedor Portofino 8 Personas",
            "dimensions": "240 x 110 x 76 cm",
            "category": "Comedores",
            "catalog_subcategory": "Mesa de comedor",
            "top_subcat": "Mesas de comedor",
            "model_name": "Portofino Mesa",
            "collection_name": "Portofino",
            "supplier": "SKANOR",
            "cost": 13800.0,
            "list_price": 37900.0,
            "cbm": 1.15,
            "production_days": 35,
            "min_order_qty": 2,
            "order_multiple": 1,
            "status": "Maestra",
            "formats": ["Creata", "Living", "Casa"],
            "cities": ["Todas"],
            "set_number": "SET-POR-01",
            "set_role": "Mesa de comedor",
            "set_qty_per_set": 1,
            "chars": ["Madera roble"],
            "first_exhibition_date": _date_offset(base_dt, -410),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "MOBMESKAMRM-BASE",
            "photo_key": "mobmeskamrm",
            "name": "Mesa de comedor Kam — Base",
            "dimensions": "160 x 70 x 72 cm",
            "category": "Comedores",
            "catalog_subcategory": "Base de mesa",
            "top_subcat": "Mesas de comedor",
            "model_name": "Kam",
            "collection_name": "Kam",
            "supplier": "CASA_AURA",
            "cost": 6200.0,
            "list_price": 16800.0,
            "cbm": 0.55,
            "production_days": 30,
            "min_order_qty": 2,
            "order_multiple": 1,
            "status": "Maestra",
            "formats": ["Creata"],
            "cities": ["Todas"],
            "set_number": "SET-KAM-01",
            "set_role": "Base",
            "set_qty_per_set": 1,
            "chars": ["Madera parota"],
            "first_exhibition_date": _date_offset(base_dt, -260),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "MOBMESKAMRM-CUB",
            "photo_key": "mobmeskamrm",
            "name": "Mesa de comedor Kam — Cubierta",
            "dimensions": "220 x 105 x 5 cm",
            "category": "Comedores",
            "catalog_subcategory": "Cubierta de mesa",
            "top_subcat": "Mesas de comedor",
            "model_name": "Kam",
            "collection_name": "Kam",
            "supplier": "CASA_AURA",
            "cost": 7400.0,
            "list_price": 19900.0,
            "cbm": 0.48,
            "production_days": 30,
            "min_order_qty": 2,
            "order_multiple": 1,
            "status": "Maestra",
            "formats": ["Creata"],
            "cities": ["Todas"],
            "set_number": "SET-KAM-01",
            "set_role": "Cubierta",
            "set_qty_per_set": 1,
            "chars": ["Madera parota"],
            "first_exhibition_date": _date_offset(base_dt, -260),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "MESA-BLOQ-MAR",
            "photo_key": "mobcombejromo",
            "name": "Mesa de comedor Bloqueart Mármol",
            "dimensions": "240 x 115 x 76 cm",
            "category": "Comedores",
            "catalog_subcategory": "Mesa de comedor",
            "top_subcat": "Mesas de comedor",
            "model_name": "Bloqueart Mármol",
            "collection_name": "Bloqueart",
            "supplier": "BLOQUEART",
            "cost": 22500.0,
            "list_price": 61900.0,
            "cbm": 1.35,
            "production_days": 150,  # PM Sec. 18: Bloqueart 150 días de producción
            "min_order_qty": 1,
            "order_multiple": 1,
            "status": "Maestra",
            "formats": ["Creata", "Casa"],
            "cities": ["Cancún"],
            "chars": ["Mármol natural"],
            "first_exhibition_date": _date_offset(base_dt, -240),
            "current_discount_pct": 20.0,
        },
        # --- RECÁMARAS Y BURÓS (incluyendo Sustituto -> hereda historia!) ---
        {
            "sku": "ATXCAMAUQSGMB",
            "photo_key": "atxcamauqsgmb",
            "name": "Cama Aurora Queen Gris",
            "dimensions": "165 x 210 x 125 cm",
            "category": "Recámaras",
            "catalog_subcategory": "Cama Queen",
            "top_subcat": "Camas y cabeceras",
            "model_name": "Aurora",
            "collection_name": "Aurora",
            "supplier": "GYC",
            "cost": 11200.0,
            "list_price": 30900.0,
            "cbm": 1.15,
            "production_days": 30,
            "min_order_qty": 2,
            "order_multiple": 1,
            "status": "Maestra",
            "formats": ["Creata", "Living"],
            "cities": ["Todas"],
            "chars": ["Tapizado lino"],
            "first_exhibition_date": _date_offset(base_dt, -380),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "PAYCAMSAJKS",
            "photo_key": "paycamsajks",
            "name": "Cama Sajonia King",
            "dimensions": "205 x 215 x 130 cm",
            "category": "Recámaras",
            "catalog_subcategory": "Cama King",
            "top_subcat": "Camas y cabeceras",
            "model_name": "Sajonia",
            "collection_name": "Sajonia",
            "supplier": "MILLET",
            "cost": 13400.0,
            "list_price": 36900.0,
            "cbm": 1.35,
            "production_days": 32,
            "min_order_qty": 2,
            "order_multiple": 1,
            "status": "Maestra",
            "formats": ["Creata", "Casa"],
            "cities": ["Todas"],
            "chars": ["Madera parota", "Estilo marino"],
            "first_exhibition_date": _date_offset(base_dt, -350),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "MOBCABMADKSRM",
            "photo_key": "mobcabmadksrm",
            "name": "Cabecera Madera King Roble",
            "dimensions": "205 x 12 x 135 cm",
            "category": "Recámaras",
            "catalog_subcategory": "Cabecera",
            "top_subcat": "Camas y cabeceras",
            "model_name": "Madera King",
            "collection_name": "",
            "supplier": "MILLET",
            "cost": 6800.0,
            "list_price": 18200.0,
            "cbm": 0.45,
            "production_days": 25,
            "min_order_qty": 2,
            "order_multiple": 1,
            "status": "Complemento",
            "formats": ["Creata", "Living"],
            "cities": ["Todas"],
            "chars": ["Madera roble"],
            "first_exhibition_date": _date_offset(base_dt, -210),
            "current_discount_pct": 25.0,
        },
        {
            "sku": "MOBBURAFRROMO",
            "photo_key": "mobburafrromo",
            "name": "Buró África Roble",
            "dimensions": "60 x 45 x 55 cm",
            "category": "Recámaras",
            "catalog_subcategory": "Buró",
            "top_subcat": "Burós",
            "model_name": "África",
            "collection_name": "África",
            "supplier": "MILLET",
            "cost": 3600.0,
            "list_price": 9900.0,
            "cbm": 0.22,
            "production_days": 25,
            "min_order_qty": 4,
            "order_multiple": 2,
            "status": "Maestra",
            "formats": ["Creata", "Living", "Casa"],
            "cities": ["Todas"],
            "chars": ["Madera roble"],
            "first_exhibition_date": _date_offset(base_dt, -340),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "MOBBURPLAPAR",
            "photo_key": "mobburplapar",
            "name": "Buró Plata Parota (clave anterior)",
            "dimensions": "58 x 44 x 54 cm",
            "category": "Recámaras",
            "catalog_subcategory": "Buró",
            "top_subcat": "Burós",
            "model_name": "Plata",
            "collection_name": "Plata",
            "supplier": "CASA_AURA",
            "cost": 3900.0,
            "list_price": 10200.0,
            "cbm": 0.22,
            "production_days": 25,
            "min_order_qty": 4,
            "order_multiple": 2,
            "status": "Rezagado",
            "formats": ["Creata", "Living"],
            "cities": ["Todas"],
            "chars": ["Madera parota"],
            "first_exhibition_date": _date_offset(base_dt, -410),
            "rezagado_start_date": _date_offset(base_dt, -20),  # Día 20 -> 45%
            "current_discount_pct": 45.0,
        },
        {
            "sku": "MOBBURBARLED",
            "photo_key": "mobburbarled",
            "name": "Buró Bariloche LED",
            "dimensions": "60 x 45 x 55 cm",
            "category": "Recámaras",
            "catalog_subcategory": "Buró",
            "top_subcat": "Burós",
            "model_name": "Bariloche",
            "collection_name": "Bariloche",
            "supplier": "CASA_AURA",
            "cost": 4100.0,
            "list_price": 11200.0,
            "cbm": 0.23,
            "production_days": 28,
            "min_order_qty": 4,
            "order_multiple": 2,
            "status": "Sustituto",
            "replaces_sku": "MOBBURPLAPAR",
            "formats": ["Creata", "Living"],
            "cities": ["Todas"],
            "chars": ["Madera parota"],
            "first_exhibition_date": _date_offset(base_dt, -25),
            "current_discount_pct": 20.0,
        },
        # --- AUXILIARES, MESAS DE SALA Y EXTERIOR ---
        {
            "sku": "ATXBUFBALSPHA",
            "photo_key": "atxbufbalspha",
            "name": "Buffet Bal Harbour",
            "dimensions": "180 x 48 x 82 cm",
            "category": "Auxiliares",
            "catalog_subcategory": "Buffet",
            "top_subcat": "Buffets y credenzas",
            "model_name": "Bal Harbour",
            "collection_name": "Bal Harbour",
            "supplier": "HANGKAI",
            "cost": 9600.0,
            "list_price": 26900.0,
            "cbm": 0.85,
            "production_days": 40,
            "min_order_qty": 2,
            "order_multiple": 1,
            "status": "Maestra",
            "formats": ["Creata", "Casa"],
            "cities": ["Todas"],
            "chars": ["Madera roble", "Estilo marino"],
            "first_exhibition_date": _date_offset(base_dt, -320),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "MOBCREADA220",
            "photo_key": "mobcreada220",
            "name": "Credenza Ada 220",
            "dimensions": "220 x 46 x 78 cm",
            "category": "Auxiliares",
            "catalog_subcategory": "Credenza",
            "top_subcat": "Buffets y credenzas",
            "model_name": "Ada",
            "collection_name": "Ada",
            "supplier": "SKANOR",
            "cost": 10800.0,
            "list_price": 29900.0,
            "cbm": 0.92,
            "production_days": 38,
            "min_order_qty": 2,
            "order_multiple": 1,
            "status": "Maestra",
            "formats": ["Creata", "Living", "Casa"],
            "cities": ["Todas"],
            "chars": ["Madera parota"],
            "first_exhibition_date": _date_offset(base_dt, -350),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "ATXLIBMAZENCA",
            "photo_key": "atxlibmazenca",
            "name": "Librero Mazatlán Encino",
            "dimensions": "110 x 40 x 205 cm",
            "category": "Auxiliares",
            "catalog_subcategory": "Librero",
            "top_subcat": "Buffets y credenzas",
            "model_name": "Mazatlán",
            "collection_name": "Mazatlán",
            "supplier": "MILLET",
            "cost": 8900.0,
            "list_price": 24500.0,
            "cbm": 0.98,
            "production_days": 35,
            "min_order_qty": 1,
            "order_multiple": 1,
            "status": "Bajo pedido",
            "formats": ["Creata"],
            "cities": ["Todas"],
            "chars": ["Madera roble"],
            "current_discount_pct": 20.0,
        },
        {
            "sku": "ATXMLAKUNROEN",
            "photo_key": "atxmlakunroen",
            "name": "Mesa lateral Kunn Roble",
            "dimensions": "55 x 55 x 58 cm",
            "category": "Mesas de sala",
            "catalog_subcategory": "Mesa lateral",
            "top_subcat": "Mesas de sala",
            "model_name": "Kunn Lateral",
            "collection_name": "Kunn",
            "supplier": "MILLET",
            "cost": 2950.0,
            "list_price": 8400.0,
            "cbm": 0.24,
            "production_days": 22,
            "min_order_qty": 4,
            "order_multiple": 2,
            "status": "Maestra",
            "formats": ["Creata", "Living", "Casa"],
            "cities": ["Todas"],
            "chars": ["Madera roble"],
            "first_exhibition_date": _date_offset(base_dt, -300),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "MOBJGOMESPARM",
            "photo_key": "mobjgomesparm",
            "name": "Juego de Mesas de Centro Parota",
            "dimensions": "110 x 110 x 38 cm",
            "category": "Mesas de sala",
            "catalog_subcategory": "Mesa de centro",
            "top_subcat": "Mesas de sala",
            "model_name": "Parota Centro",
            "collection_name": "Parota",
            "supplier": "CASA_AURA",
            "cost": 5600.0,
            "list_price": 15400.0,
            "cbm": 0.48,
            "production_days": 25,
            "min_order_qty": 2,
            "order_multiple": 1,
            "status": "Prueba",
            "formats": ["Creata", "Casa"],
            "cities": ["Cancún"],
            "chars": ["Madera parota"],
            "first_exhibition_date": _date_offset(base_dt, -42),
            "trial_start_date": _date_offset(base_dt, -42),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "KUDSCAASHBROA",
            "photo_key": "kudscaashbroa",
            "name": "Silla Exterior Ash Bronce Arena",
            "dimensions": "60 x 62 x 80 cm",
            "category": "Exterior",
            "catalog_subcategory": "Silla exterior",
            "top_subcat": "Muebles de exterior",
            "model_name": "Ash Exterior",
            "collection_name": "Ash",
            "supplier": "KUDU",
            "cost": 3100.0,
            "list_price": 8900.0,
            "cbm": 0.30,
            "production_days": 38,
            "min_order_qty": 8,
            "order_multiple": 4,
            "status": "Maestra",
            "formats": ["Creata", "Casa"],
            "cities": ["Todas"],
            "chars": ["Exterior intemperie", "Estilo marino"],
            "first_exhibition_date": _date_offset(base_dt, -330),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "KUDSCAUGABROA",
            "photo_key": "kudscaugabroa",
            "name": "Sillón Exterior Uga Bronce",
            "dimensions": "76 x 78 x 78 cm",
            "category": "Exterior",
            "catalog_subcategory": "Sillón exterior",
            "top_subcat": "Muebles de exterior",
            "model_name": "Uga Exterior",
            "collection_name": "Uga",
            "supplier": "KUDU",
            "cost": 5200.0,
            "list_price": 14900.0,
            "cbm": 0.52,
            "production_days": 38,
            "min_order_qty": 4,
            "order_multiple": 2,
            "status": "Prueba",
            "formats": ["Creata", "Casa"],
            "cities": ["Todas"],
            "chars": ["Exterior intemperie", "Estilo marino"],
            "first_exhibition_date": _date_offset(base_dt, -64),  # >= 60d -> listo para evaluar paso a Maestra!
            "trial_start_date": _date_offset(base_dt, -64),
            "current_discount_pct": 20.0,
        },
        # --- CATEGORÍAS SIMPLIFICADAS (MÍN/MÁX), OUTLET, CANDIDATO, BAJA, SIN DATOS ---
        {
            "sku": "MOBESPCOR45RM",
            "photo_key": "mobespcor45rm",
            "name": "Espejo Córdoba 45 Roble",
            "dimensions": "45 x 4 x 160 cm",
            "category": "Espejos",
            "catalog_subcategory": "Espejo de cuerpo entero",
            "top_subcat": "Espejos",
            "model_name": "Córdoba",
            "collection_name": "Córdoba",
            "supplier": "MILLET",
            "cost": 2100.0,
            "list_price": 5900.0,
            "cbm": 0.14,
            "production_days": 20,
            "min_order_qty": 4,
            "order_multiple": 2,
            "simplified_min_qty": 4,
            "simplified_max_qty": 12,
            "status": "Maestra",
            "formats": ["Creata", "Living", "Casa"],
            "cities": ["Todas"],
            "chars": ["Madera roble"],
            "first_exhibition_date": _date_offset(base_dt, -260),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "MOBESPESCPAR",
            "photo_key": "mobespescpar",
            "name": "Espejo Escorial Parota",
            "dimensions": "90 x 5 x 190 cm",
            "category": "Espejos",
            "catalog_subcategory": "Espejo decorativo",
            "top_subcat": "Espejos",
            "model_name": "Escorial",
            "collection_name": "Escorial",
            "supplier": "CASA_AURA",
            "cost": 3200.0,
            "list_price": 8400.0,
            "cbm": 0.18,
            "production_days": 22,
            "min_order_qty": 2,
            "order_multiple": 1,
            "simplified_min_qty": 2,
            "simplified_max_qty": 6,
            "status": "Outlet",
            "formats": ["Living"],
            "cities": ["Todas"],
            "chars": ["Madera parota"],
            "first_exhibition_date": _date_offset(base_dt, -420),
            "rezagado_start_date": _date_offset(base_dt, -75),
            "current_discount_pct": 55.0,
        },
        {
            "sku": "TAP-BALI-200X300",
            "photo_key": None,  # Intencionalmente sin foto en GitHub -> alerta "Sin foto"
            "name": "Tapete Bali 200x300 Lana",
            "dimensions": "200 x 300 cm",
            "category": "Tapetes",
            "catalog_subcategory": "Tapete 200x300",
            "top_subcat": "Tapetes",
            "model_name": "Bali",
            "collection_name": "Bali",
            "supplier": "KUDU",
            "cost": 3800.0,
            "list_price": 10900.0,
            "cbm": 0.15,
            "production_days": 30,
            "min_order_qty": 3,
            "order_multiple": 1,
            "simplified_min_qty": 4,
            "simplified_max_qty": 12,
            "status": "Maestra",
            "formats": ["Creata", "Living", "Casa"],
            "cities": ["Todas"],
            "chars": ["Estilo marino"],
            "first_exhibition_date": _date_offset(base_dt, -250),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "LAMP-AURA-PIE",
            "photo_key": None,  # Intencionalmente sin foto -> alerta "Sin foto"
            "name": "Lámpara de Pie Aura Latón",
            "dimensions": "42 x 42 x 165 cm",
            "category": "Lámparas",
            "catalog_subcategory": "Lámpara de pie",
            "top_subcat": "Lámparas",
            "model_name": "Aura Lámpara",
            "collection_name": "Aura",
            "supplier": "KUDU",
            "cost": 2600.0,
            "list_price": 7500.0,
            "cbm": 0.16,
            "production_days": 28,
            "min_order_qty": 4,
            "order_multiple": 2,
            "simplified_min_qty": 5,
            "simplified_max_qty": 14,
            "status": "Maestra",
            "formats": ["Creata", "Casa"],
            "cities": ["Todas"],
            "chars": ["Base metálica"],
            "first_exhibition_date": _date_offset(base_dt, -220),
            "current_discount_pct": 20.0,
        },
        {
            "sku": "CUADRO-MAR-120",
            "photo_key": None,
            "name": "Cuadro Horizonte Marino 120x90",
            "dimensions": "120 x 90 x 4 cm",
            "category": "Cuadros",
            "catalog_subcategory": "Cuadro gran formato",
            "top_subcat": "Cuadros",
            "model_name": "Horizonte Marino",
            "collection_name": "Horizonte",
            "supplier": "GYC",
            "cost": 1850.0,
            "list_price": 5200.0,
            "cbm": None,  # Faltante para probar alta incompleta
            "production_days": None,
            "min_order_qty": 2,
            "order_multiple": 1,
            "status": "Candidato",
            "onboarding_approved": 0,
            "formats": ["Creata", "Casa"],
            "cities": ["Todas"],
            "chars": ["Estilo marino"],
            "current_discount_pct": 20.0,
        },
        {
            "sku": "SOFA-ATENAS-OLD",
            "photo_key": "atx3paurblta",
            "name": "Sofá Atenas Lino (descontinuado)",
            "dimensions": "225 x 95 x 82 cm",
            "category": "Salas",
            "catalog_subcategory": "Sofá 3 plazas",
            "top_subcat": "Sofás",
            "model_name": "Atenas",
            "collection_name": "Atenas",
            "supplier": "ADS",
            "cost": 13500.0,
            "list_price": 35900.0,
            "cbm": 1.85,
            "production_days": 30,
            "min_order_qty": 1,
            "order_multiple": 1,
            "status": "Baja",
            "formats": ["Living"],
            "cities": ["Todas"],
            "chars": ["Tapizado lino"],
            "first_exhibition_date": _date_offset(base_dt, -600),
            "baja_date": _date_offset(base_dt, -15),
            "baja_closing_note": "Duración 19 meses, margen acumulado 41%, salida por cambio de colección del proveedor.",
            "current_discount_pct": 50.0,
        },
        {
            "sku": "SILLA-SINDATOS-01",
            "photo_key": None,
            "name": "Silla Niza Sin Certificar",
            "dimensions": "",
            "category": "Comedores",
            "catalog_subcategory": "Silla de comedor",
            "top_subcat": "Sillas de comedor",
            "model_name": "Niza",
            "collection_name": "",
            "supplier": "KUDU",
            "cost": 0.0,  # Costo cero -> "Sin clasificar" + bandeja "Sin datos"
            "list_price": 4900.0,
            "cbm": None,
            "production_days": None,
            "min_order_qty": 1,
            "order_multiple": 1,
            "status": "Sin definir",
            "onboarding_approved": 0,
            "formats": ["Creata"],
            "cities": ["Todas"],
            "chars": [],
            "current_discount_pct": 20.0,
        },
        {
            "sku": "SALA-SOLA-REZ",
            "photo_key": "armmon-unif-3p2p",
            "name": "Sala Sola Arena 3P-2P",
            "dimensions": "240 x 96 x 82 cm",
            "category": "Salas",
            "catalog_subcategory": "Sofá 3-2",
            "top_subcat": "Sofás",
            "model_name": "Sola",
            "collection_name": "Sola",
            "supplier": "GYC",
            "cost": 15200.0,
            "list_price": 39800.0,
            "cbm": 2.05,
            "production_days": 30,
            "min_order_qty": 1,
            "order_multiple": 1,
            "status": "Maestra",
            "formats": ["Living"],
            "cities": ["Todas"],
            "chars": ["Tapizado lino"],
            "first_exhibition_date": _date_offset(base_dt, -260),
            "current_discount_pct": 25.0,  # >100 días en piso sin venta -> Candidato a rezagado
        },
        {
            "sku": "CREDENZA-VERONA-01",
            "photo_key": "mobcrebejromo",
            "name": "Credenza Verona Nogal",
            "dimensions": "190 x 45 x 78 cm",
            "category": "Auxiliares",
            "catalog_subcategory": "Credenza",
            "top_subcat": "Buffets y credenzas",
            "model_name": "Verona",
            "collection_name": "Verona",
            "supplier": "SKANOR",
            "cost": 11500.0,
            "list_price": 29900.0,
            "cbm": 0.88,
            "production_days": 40,
            "min_order_qty": 2,
            "order_multiple": 1,
            "status": "Rezagado",
            "formats": ["Creata", "Living"],
            "cities": ["Todas"],
            "chars": ["Madera roble"],
            "first_exhibition_date": _date_offset(base_dt, -420),
            "rezagado_start_date": _date_offset(base_dt, -32),  # Día 32 -> 50% + sugerencia Outlet!
            "current_discount_pct": 50.0,
        },
    ]

    prod_ids: Dict[str, int] = {}
    pending_replaces: List[Tuple[str, str]] = []

    for p in products_spec:
        certified = {
            "cost": p["cost"] > 0,
            "cbm": p.get("cbm") is not None,
            "production_days": p.get("production_days") is not None,
            "min_order_qty": True,
        }
        conn.execute(
            """
            INSERT OR IGNORE INTO products (
                sku, photo_key, name, dimensions, category, catalog_subcategory,
                top_subcategory_id, model_name, collection_name, supplier_id,
                cost, list_price, cbm, production_days, min_order_qty, order_multiple,
                status, allowed_formats_json, allowed_cities_json, is_top_manual,
                characteristics_json, set_number, set_role, set_qty_per_set, is_modular,
                simplified_min_qty, simplified_max_qty,
                created_at, first_exhibition_date, trial_start_date, rezagado_start_date,
                baja_date, baja_closing_note, current_discount_pct,
                onboarding_approved, certified_fields_json, odoo_synced_at
            ) VALUES (
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?
            )
            """,
            (
                p["sku"],
                p.get("photo_key"),
                p["name"],
                p.get("dimensions", ""),
                p["category"],
                p.get("catalog_subcategory", ""),
                subcat_ids[p["top_subcat"]],
                p["model_name"],
                p.get("collection_name", ""),
                sup_ids[p["supplier"]],
                p["cost"],
                p["list_price"],
                p.get("cbm"),
                p.get("production_days"),
                p.get("min_order_qty", 1),
                p.get("order_multiple", 1),
                p["status"],
                json.dumps(p.get("formats", ["Creata"]), ensure_ascii=False),
                json.dumps(p.get("cities", ["Todas"]), ensure_ascii=False),
                p.get("is_top_manual"),
                json.dumps(p.get("chars", []), ensure_ascii=False),
                p.get("set_number"),
                p.get("set_role"),
                p.get("set_qty_per_set", 1),
                p.get("is_modular", 0),
                p.get("simplified_min_qty"),
                p.get("simplified_max_qty"),
                now,
                p.get("first_exhibition_date"),
                p.get("trial_start_date"),
                p.get("rezagado_start_date"),
                p.get("baja_date"),
                p.get("baja_closing_note"),
                p.get("current_discount_pct", 20.0),
                p.get("onboarding_approved", 1),
                json.dumps(certified, ensure_ascii=False),
                now,
            ),
        )
        row = conn.execute("SELECT id FROM products WHERE sku = ?", (p["sku"],)).fetchone()
        pid = int(row["id"])
        prod_ids[p["sku"]] = pid

        if p.get("set_number"):
            conn.execute(
                """
                INSERT OR IGNORE INTO product_set_memberships (set_number, product_id, role, qty_per_set)
                VALUES (?, ?, ?, ?)
                """,
                (p["set_number"], pid, p.get("set_role", ""), p.get("set_qty_per_set", 1)),
            )
        if p.get("replaces_sku"):
            pending_replaces.append((p["sku"], p["replaces_sku"]))

    for new_sku, old_sku in pending_replaces:
        conn.execute(
            "UPDATE products SET replaces_product_id = ? WHERE id = ?",
            (prod_ids[old_sku], prod_ids[new_sku]),
        )

    return prod_ids


def _seed_inventory_and_pos(
    conn: sqlite3.Connection,
    prod_ids: Dict[str, int],
    sup_ids: Dict[str, int],
    store_ids: Dict[str, int],
    loc_ids: Dict[str, int],
    now: str,
    base_dt: date,
) -> None:
    """Puebla existencias por ubicación (CEDIS, Piso, Bodega, Rezagados, Reparaciones, Outlet)
    y órdenes de compra abiertas (normales, vencidas <90d y vencidas >90d para D2)."""
    if conn.execute("SELECT COUNT(*) AS c FROM inventory_balances").fetchone()["c"] > 0:
        return

    # Mapa SKU -> {loc_code: (physical, reserved)}
    # Calibrado a PM Sec. 19:
    # - Galardi: 5 disp CEDIS, 13 en piso (PC 4, COL 4, PLA 3, CC 2)
    # - Kassia: 52 disp CEDIS (~350d cobertura) + 10 por llegar
    # - Silla Live: 4 disp CEDIS + 14 por llegar
    # - Kam Base vs Cubierta: 5 bases vs 3 cubiertas -> 3 sets disponibles + alerta Set incompleto
    inv_map: Dict[str, Dict[str, Tuple[float, float]]] = {
        "ARMMAT-MOD-UNIF": {"CEDIS": (6, 1), "PC_PISO": (1, 0), "COL_PISO": (1, 0), "PLA_PISO": (1, 0), "CC_PISO": (1, 0), "COL_BOD": (1, 0)},
        "ARMMAR-UNIF-3P2P": {"CEDIS": (8, 0), "PC_PISO": (1, 0), "COL_PISO": (1, 0), "PLA_PISO": (1, 0)},
        "CVVSALAARIOF": {"CEDIS": (2, 0), "PC_PISO": (1, 0), "CC_PISO": (1, 0)},
        "CVVSALAARIOI": {"CEDIS": (5, 0), "PC_PISO": (1, 0), "COL_PISO": (1, 0)},
        "CVVSALLEXPROL": {"CEDIS": (4, 0), "COL_PISO": (1, 0), "REZAGADOS": (3, 0)},
        "YO1PZURSA07RM": {"CEDIS": (10, 1), "PC_PISO": (2, 0), "COL_PISO": (2, 0), "PLA_PISO": (1, 0), "CC_PISO": (1, 0)},
        "YO3PZAMALUIV": {"CEDIS": (9, 0), "PC_PISO": (1, 0), "CC_PISO": (1, 0), "PC_BOD": (2, 0)},
        # Referencia PM Sec. 19: Sala modular Galardi (5 disp CEDIS, 13 en piso tiendas)
        "GALARDI-MOD-BEI": {"CEDIS": (7, 2), "PC_PISO": (4, 0), "COL_PISO": (4, 0), "PLA_PISO": (3, 0), "CC_PISO": (2, 0)},
        "GALARDI-MOD-CHAISE": {"CEDIS": (4, 0), "PC_PISO": (2, 0), "COL_PISO": (2, 0), "PLA_PISO": (1, 0), "CC_PISO": (1, 0)},
        # Referencia PM Sec. 19: Sala modular Kassia (52 disp CEDIS -> ~350d sobrestock!)
        "KASSIA-MOD-GRIS": {"CEDIS": (52, 0), "PC_PISO": (1, 0), "COL_PISO": (1, 0), "PLA_PISO": (1, 0)},
        # Referencia PM Sec. 19: Sillas de comedor Top
        "SILLA-PORTOFINO-ROB": {"CEDIS": (46, 6), "PC_PISO": (8, 0), "COL_PISO": (8, 0), "PLA_PISO": (6, 0), "CC_PISO": (6, 0), "PC_BOD": (6, 0)},
        "SILLA-VELTA-NOG": {"CEDIS": (34, 4), "PC_PISO": (6, 0), "COL_PISO": (6, 0), "PLA_PISO": (6, 0)},
        # Referencia PM Sec. 19: Silla Live (4 disp CEDIS + 14 por llegar -> rojo disponibilidad)
        "SILLA-LIVE-NEG": {"CEDIS": (6, 2), "PC_PISO": (6, 0), "COL_PISO": (6, 0), "PLA_PISO": (4, 0), "CC_PISO": (4, 0)},
        "SILLA-OVA-BEI": {"CEDIS": (22, 0), "PC_PISO": (6, 0), "COL_PISO": (6, 0), "PLA_PISO": (4, 0)},
        "SILLA-PETUNIA-LIN": {"CEDIS": (18, 0), "PC_PISO": (6, 0), "CC_PISO": (4, 0)},
        "SILLA-MYKONOS-NAT": {"CEDIS": (16, 0), "PC_PISO": (4, 0), "CC_PISO": (4, 0)},
        "SILLA-LIO-TER": {"CEDIS": (28, 0), "COL_PISO": (6, 0), "PLA_PISO": (6, 0)},
        "SILLA-KUNN-ENC": {"CEDIS": (14, 0), "PC_PISO": (4, 0), "COL_PISO": (4, 0), "PLA_PISO": (4, 0)},
        # Mesas y sets
        "ATXMDKUNROEN": {"CEDIS": (6, 0), "PC_PISO": (1, 0), "COL_PISO": (1, 0), "PLA_PISO": (1, 0)},
        "MESA-PORTOFINO-8P": {"CEDIS": (5, 0), "PC_PISO": (1, 0), "COL_PISO": (1, 0), "PLA_PISO": (1, 0), "CC_PISO": (1, 0)},
        # Set incompleto 1:1 (5 bases vs 3 cubiertas -> 3 sets disponibles)
        "MOBMESKAMRM-BASE": {"CEDIS": (5, 0), "PC_PISO": (1, 0), "INCOMPLETOS": (1, 0)},
        "MOBMESKAMRM-CUB": {"CEDIS": (3, 0), "PC_PISO": (1, 0)},
        "MESA-BLOQ-MAR": {"CEDIS": (3, 0), "PC_PISO": (1, 0), "CC_PISO": (1, 0)},
        # Recámaras y burós
        "ATXCAMAUQSGMB": {"CEDIS": (8, 0), "PC_PISO": (1, 0), "COL_PISO": (1, 0), "PLA_PISO": (1, 0)},
        "PAYCAMSAJKS": {"CEDIS": (7, 1), "PC_PISO": (1, 0), "CC_PISO": (1, 0)},
        "MOBCABMADKSRM": {"CEDIS": (6, 0), "PC_PISO": (1, 0)},
        "MOBBURAFRROMO": {"CEDIS": (12, 0), "PC_PISO": (2, 0), "COL_PISO": (2, 0), "PLA_PISO": (2, 0), "CC_PISO": (2, 0)},
        "MOBBURPLAPAR": {"CEDIS": (6, 0), "REZAGADOS": (4, 0), "COL_PISO": (1, 0)},
        "MOBBURBARLED": {"CEDIS": (2, 0), "PC_PISO": (2, 0)},
        # Auxiliares, mesas de sala, exterior
        "ATXBUFBALSPHA": {"CEDIS": (2, 0), "PC_PISO": (1, 0), "CC_PISO": (1, 0), "REPARACIONES": (1, 0)},
        "MOBCREADA220": {"CEDIS": (3, 0), "PC_PISO": (1, 0), "COL_PISO": (1, 0), "PLA_PISO": (1, 0)},
        "ATXLIBMAZENCA": {"CEDIS": (0, 0)},
        "ATXMLAKUNROEN": {"CEDIS": (10, 0), "PC_PISO": (2, 0), "COL_PISO": (2, 0), "PLA_PISO": (1, 0), "CC_PISO": (1, 0), "PC_BOD": (5, 0)},  # PC_BOD excedente transferible!
        "MOBJGOMESPARM": {"CEDIS": (3, 0), "PC_PISO": (1, 0), "CC_PISO": (1, 0)},
        "KUDSCAASHBROA": {"CEDIS": (12, 0), "PC_PISO": (4, 0), "CC_PISO": (4, 0)},
        "KUDSCAUGABROA": {"CEDIS": (4, 0), "PC_PISO": (2, 0), "CC_PISO": (2, 0)},
        # Simplificados, Outlet, Candidato, Baja, Sin datos
        "MOBESPCOR45RM": {"CEDIS": (2, 0), "PC_PISO": (1, 0), "COL_PISO": (1, 0)},  # Bajo mínimo simplificado (4) -> pide hasta máx (12)
        "MOBESPESCPAR": {"OUTLET": (5, 0), "COL_PISO": (1, 0)},
        "TAP-BALI-200X300": {"CEDIS": (1, 0), "PC_PISO": (1, 0), "CC_PISO": (1, 0)},
        "LAMP-AURA-PIE": {"CEDIS": (2, 0), "PC_PISO": (1, 0), "CC_PISO": (1, 0)},
        "CUADRO-MAR-120": {"CEDIS": (0, 0)},
        "SOFA-ATENAS-OLD": {"CEDIS": (0, 0)},
        "SILLA-SINDATOS-01": {"CEDIS": (2, 0)},
        "SALA-SOLA-REZ": {"CEDIS": (6, 0), "COL_PISO": (1, 0), "PLA_PISO": (1, 0)},  # >100d en piso sin venta
        "CREDENZA-VERONA-01": {"CEDIS": (8, 0), "REZAGADOS": (3, 0)},  # Sin exhibir + sin venta 12m -> lista liberación
    }

    for sku, loc_entries in inv_map.items():
        pid = prod_ids[sku]
        for loc_code, (phys, resv) in loc_entries.items():
            conn.execute(
                """
                INSERT INTO inventory_balances (product_id, location_id, qty_physical, qty_reserved, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (pid, loc_ids[loc_code], phys, resv, now),
            )

    # Órdenes de compra abiertas e históricas
    pos_spec = [
        # 1. Galardi: 42 pzas por llegar para inventario (vigente, llega en 12 días)
        {
            "po_number": "OC-2026-0101",
            "supplier": "ADS",
            "order_date": _date_offset(base_dt, -26),
            "original_promised_date": _date_offset(base_dt, 12),
            "current_promised_date": _date_offset(base_dt, 12),
            "status": "open",
            "is_for_customer_order": 0,
            "lines": [("GALARDI-MOD-BEI", 42, 21500.0, 0), ("GALARDI-MOD-CHAISE", 14, 9800.0, 0)],
        },
        # 2. Galardi: 21 pzas ligadas a ventas de clientes (NO cuentan en Por llegar para inventario — PM p. 25!)
        {
            "po_number": "OC-2026-0102-CLI",
            "supplier": "ADS",
            "order_date": _date_offset(base_dt, -20),
            "original_promised_date": _date_offset(base_dt, 18),
            "current_promised_date": _date_offset(base_dt, 18),
            "status": "open",
            "is_for_customer_order": 1,
            "lines": [("GALARDI-MOD-BEI", 21, 21500.0, 1)],
        },
        # 3. Kassia: 10 pzas por llegar con sobrestock -> alerta "Pausar o cancelar orden abierta" (PM Sec. 19!)
        {
            "po_number": "OC-2026-0103",
            "supplier": "HANGKAI",
            "order_date": _date_offset(base_dt, -35),
            "original_promised_date": _date_offset(base_dt, 25),
            "current_promised_date": _date_offset(base_dt, 25),
            "status": "open",
            "is_for_customer_order": 0,
            "lines": [("KASSIA-MOD-GRIS", 10, 17400.0, 0)],
        },
        # 4. Silla Live: 14 pzas por llegar (PM Sec. 19!)
        {
            "po_number": "OC-2026-0104",
            "supplier": "HANGKAI",
            "order_date": _date_offset(base_dt, -50),
            "original_promised_date": _date_offset(base_dt, 9),
            "current_promised_date": _date_offset(base_dt, 9),
            "status": "open",
            "is_for_customer_order": 0,
            "lines": [("SILLA-LIVE-NEG", 14, 1820.0, 0)],
        },
        # 5. Orden vencida < 90 días (24 días de atraso): SIGUE contando en Por llegar con marca roja y ETA hoy+15d
        {
            "po_number": "OC-2026-0088-ATR",
            "supplier": "SKANOR",
            "order_date": _date_offset(base_dt, -110),
            "original_promised_date": _date_offset(base_dt, -24),
            "current_promised_date": _date_offset(base_dt, -24),
            "status": "open",
            "is_for_customer_order": 0,
            "lines": [("MOBCREADA220", 6, 10800.0, 0), ("SILLA-PORTOFINO-ROB", 24, 2150.0, 0)],
        },
        # 6. Orden vencida > 90 días (115 días de atraso) — DECISIÓN D2:
        #    NO cuenta en Por llegar ni Total para vender cuando exclude_po_overdue_enabled=true,
        #    pero SÍ muestra alerta roja "Orden vencida más de 90 días" con Cancelar / Exigir fecha!
        {
            "po_number": "OC-2025-0912-V90",
            "supplier": "HANGKAI",
            "order_date": _date_offset(base_dt, -205),
            "original_promised_date": _date_offset(base_dt, -115),
            "current_promised_date": _date_offset(base_dt, -115),
            "status": "open",
            "is_for_customer_order": 0,
            "lines": [("ATXBUFBALSPHA", 12, 9600.0, 0)],
        },
        # 7. Segunda orden vencida > 90 días (132 días de atraso) en ARMMAT-MOD-UNIF
        {
            "po_number": "OC-2025-0874-V90",
            "supplier": "ADS",
            "order_date": _date_offset(base_dt, -180),
            "original_promised_date": _date_offset(base_dt, -132),
            "current_promised_date": _date_offset(base_dt, -132),
            "status": "open",
            "is_for_customer_order": 0,
            "lines": [("ARMMAT-MOD-UNIF", 4, 18500.0, 0)],
        },
        # 8. Llegada próxima en 8 días (para tarjeta "Llegadas en 15 días")
        {
            "po_number": "OC-2026-0110",
            "supplier": "MILLET",
            "order_date": _date_offset(base_dt, -30),
            "original_promised_date": _date_offset(base_dt, 8),
            "current_promised_date": _date_offset(base_dt, 8),
            "status": "open",
            "is_for_customer_order": 0,
            "lines": [("ATXMDKUNROEN", 4, 12400.0, 0), ("YO1PZURSA07RM", 6, 5400.0, 0)],
        },
        # 9-11. Órdenes recibidas históricas (para desempeño de proveedores y tiempo de entrega real medido)
        {
            "po_number": "OC-2026-0041",
            "supplier": "ADS",
            "order_date": _date_offset(base_dt, -140),
            "original_promised_date": _date_offset(base_dt, -105),
            "current_promised_date": _date_offset(base_dt, -102),
            "received_date": _date_offset(base_dt, -102),
            "status": "received",
            "is_for_customer_order": 0,
            "lines": [("ARMMAT-MOD-UNIF", 10, 18500.0, 0)],
        },
        {
            "po_number": "OC-2026-0052",
            "supplier": "HANGKAI",
            "order_date": _date_offset(base_dt, -170),
            "original_promised_date": _date_offset(base_dt, -90),
            "current_promised_date": _date_offset(base_dt, -82),
            "received_date": _date_offset(base_dt, -82),
            "status": "received",
            "is_for_customer_order": 0,
            "lines": [("SILLA-LIVE-NEG", 36, 1820.0, 0)],
        },
        {
            "po_number": "OC-2026-0063",
            "supplier": "SKANOR",
            "order_date": _date_offset(base_dt, -160),
            "original_promised_date": _date_offset(base_dt, -75),
            "current_promised_date": _date_offset(base_dt, -68),
            "received_date": _date_offset(base_dt, -68),
            "status": "received",
            "is_for_customer_order": 0,
            "lines": [("SILLA-PORTOFINO-ROB", 48, 2150.0, 0)],
        },
    ]

    for po in pos_spec:
        cur = conn.execute(
            """
            INSERT INTO purchase_orders (
                po_number, supplier_id, order_date, original_promised_date,
                current_promised_date, received_date, status, is_for_customer_order,
                notes, created_by, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'compras', ?)
            """,
            (
                po["po_number"],
                sup_ids[po["supplier"]],
                po["order_date"],
                po["original_promised_date"],
                po["current_promised_date"],
                po.get("received_date"),
                po["status"],
                po["is_for_customer_order"],
                "Orden inicial de catálogo sandbox",
                now,
            ),
        )
        po_id = int(cur.lastrowid)
        conn.execute(
            """
            INSERT INTO purchase_order_history (
                po_id, event_type, old_promised_date, new_promised_date,
                comment, created_by, created_at
            ) VALUES (?, 'created', NULL, ?, ?, 'compras', ?)
            """,
            (po_id, po["original_promised_date"], f"Alta de orden {po['po_number']}", now),
        )
        for sku, qty, ucost, is_cust in po["lines"]:
            lstatus = "received" if po["status"] == "received" else "open"
            qrec = qty if po["status"] == "received" else 0
            conn.execute(
                """
                INSERT INTO purchase_order_lines (
                    po_id, product_id, qty_ordered, qty_received, unit_cost,
                    is_for_customer_order, line_status
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (po_id, prod_ids[sku], qty, qrec, ucost, is_cust, lstatus),
            )


def _seed_sales_and_peaks(
    conn: sqlite3.Connection,
    prod_ids: Dict[str, int],
    store_ids: Dict[str, int],
    now: str,
    base_dt: date,
) -> None:
    """Genera 24 meses de ventas limpias + estacionalidad (nov 1.80, sep 0.71) + picos + co-ventas."""
    if conn.execute("SELECT COUNT(*) AS c FROM sales_history").fetchone()["c"] > 0:
        return

    rng = random.Random(20261210)
    # Metas de unidades limpias en los últimos 12 meses por SKU (calibrado a PM Sec. 19)
    annual_targets: Dict[str, int] = {
        "ARMMAT-MOD-UNIF": 42,
        "ARMMAR-UNIF-3P2P": 34,
        "CVVSALAARIOF": 6,        # En prueba 45d
        "CVVSALAARIOI": 18,
        "CVVSALLEXPROL": 8,       # Rezagado lento
        "YO1PZURSA07RM": 48,
        "YO3PZAMALUIV": 30,
        "GALARDI-MOD-BEI": 146,   # PM Sec. 19: 146 piezas en 12m!
        "GALARDI-MOD-CHAISE": 64,
        "KASSIA-MOD-GRIS": 54,    # PM Sec. 19: 54 piezas en 12m!
        "SILLA-PORTOFINO-ROB": 384,  # PM Sec. 19: 384!
        "SILLA-VELTA-NOG": 259,      # PM Sec. 19: 259!
        "SILLA-LIVE-NEG": 205,       # PM Sec. 19: 205!
        "SILLA-OVA-BEI": 150,        # PM Sec. 19: 150!
        "SILLA-PETUNIA-LIN": 121,    # PM Sec. 19: 121!
        "SILLA-MYKONOS-NAT": 93,     # PM Sec. 19: 93!
        "SILLA-LIO-TER": 89,         # PM Sec. 19: 89 (vendida a descuento agresivo >=35%)
        "SILLA-KUNN-ENC": 72,        # PM Sec. 19: 72!
        "ATXMDKUNROEN": 28,
        "MESA-PORTOFINO-8P": 44,
        "MOBMESKAMRM-BASE": 18,
        "MOBMESKAMRM-CUB": 18,
        "MESA-BLOQ-MAR": 12,
        "ATXCAMAUQSGMB": 36,
        "PAYCAMSAJKS": 32,
        "MOBCABMADKSRM": 16,
        "MOBBURAFRROMO": 56,
        "MOBBURPLAPAR": 20,
        "MOBBURBARLED": 4,
        "ATXBUFBALSPHA": 24,
        "MOBCREADA220": 32,
        "ATXLIBMAZENCA": 10,      # Bajo pedido -> se marcarán is_special_order=1
        "ATXMLAKUNROEN": 40,
        "MOBJGOMESPARM": 5,       # Prueba 42d
        "KUDSCAASHBROA": 60,
        "KUDSCAUGABROA": 18,      # Prueba 64d fuerte (>90% subcat) -> sugerencia Maestra!
        "MOBESPCOR45RM": 30,
        "MOBESPESCPAR": 6,
        "TAP-BALI-200X300": 26,
        "LAMP-AURA-PIE": 34,
        "SOFA-ATENAS-OLD": 4,
        "SALA-SOLA-REZ": 3,       # Solo hace >120 días, 0 en últimos 115 días!
        "CREDENZA-VERONA-01": 0,  # Sin venta en 12 meses -> lista de liberación!
    }

    # Cargar precios/costos para generar líneas coherentes
    prod_meta = {
        r["sku"]: dict(r)
        for r in conn.execute("SELECT id, sku, model_name, cost, list_price, status, current_discount_pct FROM products").fetchall()
    }
    store_weights = [("PC", 0.34), ("COL", 0.28), ("PLA", 0.20), ("CC", 0.18)]

    def pick_store() -> int:
        x = rng.random()
        acc = 0.0
        for code, w in store_weights:
            acc += w
            if x <= acc:
                return store_ids[code]
        return store_ids["PC"]

    # Construir 24 meses hacia atrás desde el mes anterior al actual + mes en curso
    months_list: List[Tuple[int, int]] = []
    y, m = base_dt.year, base_dt.month
    for _ in range(24):
        months_list.append((y, m))
        m -= 1
        if m == 0:
            m = 12
            y -= 1
    months_list.reverse()  # Más antiguo a más reciente (24 meses)

    sales_rows: List[Tuple[Any, ...]] = []
    folio_seq = 10000

    for sku, target_12m in annual_targets.items():
        if target_12m <= 0:
            continue
        meta = prod_meta[sku]
        pid = meta["id"]
        list_p = float(meta["list_price"])
        cost_p = float(meta["cost"])
        is_special = 1 if meta["status"] == "Bajo pedido" else 0

        # Normalizar estacionalidad para que los últimos 12 meses sumen exactamente target_12m
        recent_12 = months_list[-12:]
        older_12 = months_list[:12]

        def allocate_year(months_seq: List[Tuple[int, int]], total_units: int, allow_recent: bool = True) -> List[Tuple[int, int, int]]:
            if total_units <= 0:
                return []
            weights = []
            for idx_m, (yy, mm) in enumerate(months_seq):
                w = MONTH_SEASONALITY[mm]
                # Casos especiales de ventana temporal:
                if sku in ("CVVSALAARIOF", "MOBJGOMESPARM") and allow_recent and idx_m < 10:
                    w = 0.0
                if sku == "KUDSCAUGABROA" and allow_recent and idx_m < 9:
                    w = 0.0
                if sku == "MOBBURBARLED" and allow_recent and idx_m < 11:
                    w = 0.0
                if sku == "SALA-SOLA-REZ" and allow_recent and idx_m >= 8:
                    w = 0.0  # Sin venta últimos 4 meses (>100 días en piso sin venta)
                if sku == "SOFA-ATENAS-OLD" and allow_recent and idx_m >= 9:
                    w = 0.0
                weights.append(w)
            wsum = sum(weights)
            if wsum <= 0:
                return []
            raw_alloc = [total_units * w / wsum for w in weights]
            int_alloc = [int(v) for v in raw_alloc]
            rem = total_units - sum(int_alloc)
            # Repartir residuo por fracción más alta
            frac_order = sorted(range(len(weights)), key=lambda i: raw_alloc[i] - int_alloc[i], reverse=True)
            for idx_i in frac_order[:rem]:
                int_alloc[idx_i] += 1
            return [(months_seq[i][0], months_seq[i][1], int_alloc[i]) for i in range(len(months_seq)) if int_alloc[i] > 0]

        # Año anterior (~91% del año actual para reflejar crecimiento ~10%)
        prev_year_total = 0 if sku in ("CVVSALAARIOF", "MOBJGOMESPARM", "KUDSCAUGABROA", "MOBBURBARLED") else max(1, int(round(target_12m * 0.91)))
        allocs = allocate_year(older_12, prev_year_total, allow_recent=False) + allocate_year(recent_12, target_12m, allow_recent=True)

        for yy, mm, qty_month in allocs:
            # Dividir el mes en transacciones realistas (1-4 unidades por boleto, sillas 4-6)
            max_ticket = 6 if "SILLA" in sku else 2
            remaining = qty_month
            while remaining > 0:
                u = min(remaining, rng.randint(1, max_ticket))
                remaining -= u
                day_max = 26 if (yy == base_dt.year and mm == base_dt.month) else 28
                day = rng.randint(1, max(1, min(day_max, base_dt.day if (yy == base_dt.year and mm == base_dt.month) else 28)))
                sdate = f"{yy:04d}-{mm:02d}-{day:02d}"
                folio_seq += 1
                folio = f"V-{yy}-{folio_seq:06d}"

                # Descuento realista según perfil del producto y mes
                if sku == "SILLA-LIO-TER":
                    disc = 35.0 if rng.random() < 0.78 else 40.0  # Rota con descuento!
                elif sku in ("CVVSALLEXPROL", "MOBBURPLAPAR"):
                    disc = 40.0
                elif sku == "MOBESPESCPAR":
                    disc = 55.0
                elif mm == 11:
                    disc = 25.0 if rng.random() < 0.6 else 30.0  # Buen Fin
                elif sku in ("ARMMAR-UNIF-3P2P", "SILLA-OVA-BEI", "YO1PZURSA07RM"):
                    # Variación de descuento en últimos 90d para sensibilidad al precio
                    days_ago = (base_dt - date(yy, mm, day)).days
                    if 35 <= days_ago <= 64:
                        disc = 30.0
                    else:
                        disc = 20.0
                else:
                    disc = 20.0 if rng.random() < 0.75 else 25.0

                net_p = round(list_p * (1.0 - disc / 100.0), 2)
                est_flag = 1 if (yy < base_dt.year or (yy == base_dt.year and mm <= base_dt.month - 4)) else 0
                sales_rows.append(
                    (
                        sdate,
                        folio,
                        pid,
                        sku,
                        pick_store(),
                        float(u),
                        net_p,
                        list_p,
                        disc,
                        est_flag,
                        cost_p,
                        "Tienda",
                        is_special,
                        0,
                        None,
                        "historico" if est_flag else "odoo",
                    )
                )

    # Co-ventas realistas en mismos folios (para reporte "Productos que se venden juntos")
    co_pairs = [
        ("MESA-PORTOFINO-8P", 1, "SILLA-PORTOFINO-ROB", 6),
        ("ATXMDKUNROEN", 1, "SILLA-KUNN-ENC", 6),
        ("ARMMAT-MOD-UNIF", 1, "ATXMLAKUNROEN", 2),
        ("ATXCAMAUQSGMB", 1, "MOBBURAFRROMO", 2),
        ("PAYCAMSAJKS", 1, "MOBBURAFRROMO", 2),
    ]
    for idx_c in range(12):
        sdate = _date_offset(base_dt, -(15 + idx_c * 14))
        sid = store_ids["PC" if idx_c % 2 == 0 else "COL"]
        sku_a, ua, sku_b, ub = co_pairs[idx_c % len(co_pairs)]
        folio = f"V-CO-{idx_c + 1:04d}"
        for s_item, u_item in ((sku_a, ua), (sku_b, ub)):
            m_it = prod_meta[s_item]
            net_p = round(float(m_it["list_price"]) * 0.80, 2)
            sales_rows.append(
                (
                    sdate, folio, m_it["id"], s_item, sid, float(u_item),
                    net_p, float(m_it["list_price"]), 20.0, 0, float(m_it["cost"]),
                    "Tienda", 0, 0, None, "odoo",
                )
            )

    # 2 devoluciones para validar venta neta de devoluciones
    for sku_ret, days_back in (("ARMMAR-UNIF-3P2P", 40), ("SILLA-VELTA-NOG", 22)):
        m_it = prod_meta[sku_ret]
        net_p = round(float(m_it["list_price"]) * 0.80, 2)
        sales_rows.append(
            (
                _date_offset(base_dt, -days_back),
                f"DEV-{days_back}",
                m_it["id"],
                sku_ret,
                store_ids["COL"],
                -1.0,
                net_p,
                float(m_it["list_price"]),
                20.0,
                0,
                float(m_it["cost"]),
                "Tienda",
                0,
                1,
                None,
                "odoo",
            )
        )

    # Caso PM Sec. 19: Folio de $600 mil con productos variados -> se queda como venta normal de Tienda
    folio_600 = "FAC-2026-9003"
    sdate_600 = _date_offset(base_dt, -48)
    for sku_v, u_v in (
        ("ARMMAT-MOD-UNIF", 3),
        ("MESA-PORTOFINO-8P", 3),
        ("PAYCAMSAJKS", 4),
        ("MOBCREADA220", 4),
        ("YO3PZAMALUIV", 3),
    ):
        m_it = prod_meta[sku_v]
        net_p = round(float(m_it["list_price"]) * 0.80, 2)
        sales_rows.append(
            (
                sdate_600, folio_600, m_it["id"], sku_v, store_ids["PC"], float(u_v),
                net_p, float(m_it["list_price"]), 20.0, 0, float(m_it["cost"]),
                "Tienda", 0, 0, None, "odoo",
            )
        )

    # Ventas canal Proyecto (se excluyen de toda estadística)
    proj_date = _date_offset(base_dt, -65)
    m_por = prod_meta["SILLA-PORTOFINO-ROB"]
    sales_rows.append(
        (
            proj_date, "PRY-2026-001", m_por["id"], "SILLA-PORTOFINO-ROB", store_ids["PC"],
            40.0, 4400.0, float(m_por["list_price"]), 29.0, 0, float(m_por["cost"]),
            "Proyecto", 0, 0, None, "odoo",
        )
    )

    conn.executemany(
        """
        INSERT INTO sales_history (
            sale_date, folio, product_id, sku, store_id, units,
            net_price_unit, list_price_unit, discount_pct, discount_estimated,
            unit_cost, channel, is_special_order, is_return, peak_id, source
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        sales_rows,
    )

    # --- PICOS DE VENTA POR CLASIFICAR (PM Sec. 15 y 19) ---
    peaks_spec = [
        # 1. Folio con 120 sillas mismo modelo (PM Sec. 19!)
        {
            "sku": "SILLA-PORTOFINO-ROB",
            "folio": "FAC-2026-9001",
            "date": _date_offset(base_dt, -35),
            "detection_type": "folio_piezas",
            "units": 120.0,
            "amount": 120.0 * 4800.0,
            "classification": "Sin clasificar",
            "notes": "Folio hotelero con 120 sillas Portofino; pendiente clasificación comercial",
        },
        # 2. Folio >= $1,000,000 MXN (PM Sec. 15!)
        {
            "sku": "GALARDI-MOD-BEI",
            "folio": "FAC-2026-9002",
            "date": _date_offset(base_dt, -28),
            "detection_type": "folio_monto",
            "units": 24.0,
            "amount": 1152000.0,
            "classification": "Sin clasificar",
            "notes": "Folio residencial por $1,152,000 sin IVA",
        },
        # 3. Partida >= 20 sillas (Velta)
        {
            "sku": "SILLA-VELTA-NOG",
            "folio": "FAC-2026-9004",
            "date": _date_offset(base_dt, -18),
            "detection_type": "folio_piezas",
            "units": 24.0,
            "amount": 24.0 * 4480.0,
            "classification": "Sin clasificar",
            "notes": "Partida de 24 sillas Velta en un solo folio",
        },
        # 4. Mes atípico (>2.5x promedio 6m)
        {
            "sku": "YO3PZAMALUIV",
            "folio": "MES-ATIPICO-01",
            "date": _date_offset(base_dt, -12),
            "detection_type": "mes_atipico",
            "units": 14.0,
            "amount": 14.0 * 34000.0,
            "classification": "Sin clasificar",
            "notes": "Venta mensual superior a 2.5 veces el promedio de 6 meses",
        },
    ]
    for pk in peaks_spec:
        m_it = prod_meta[pk["sku"]]
        p_cur = conn.execute(
            """
            INSERT INTO sales_peaks (
                product_id, model_name, folio, period_ym, detection_type,
                magnitude_units, magnitude_amount, classification, notes, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                m_it["id"],
                m_it["model_name"],
                pk["folio"],
                pk["date"][:7],
                pk["detection_type"],
                pk["units"],
                pk["amount"],
                pk["classification"],
                pk["notes"],
                now,
            ),
        )
        peak_id = int(p_cur.lastrowid)
        unit_net = round(pk["amount"] / pk["units"], 2)
        conn.execute(
            """
            INSERT INTO sales_history (
                sale_date, folio, product_id, sku, store_id, units,
                net_price_unit, list_price_unit, discount_pct, discount_estimated,
                unit_cost, channel, is_special_order, is_return, peak_id, source
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 20.0, 0, ?, 'Tienda', 0, 0, ?, 'odoo')
            """,
            (
                pk["date"],
                pk["folio"],
                m_it["id"],
                pk["sku"],
                store_ids["PC"],
                pk["units"],
                unit_net,
                float(m_it["list_price"]),
                float(m_it["cost"]),
                peak_id,
            ),
        )


def _seed_daily_snapshots(
    conn: sqlite3.Connection,
    prod_ids: Dict[str, int],
    loc_ids: Dict[str, int],
    base_dt: date,
) -> None:
    """Genera 95 días de foto diaria para habilitar días en piso, quiebres y sensibilidad al precio."""
    if conn.execute("SELECT COUNT(*) AS c FROM daily_snapshots").fetchone()["c"] > 0:
        return

    # Leer saldos actuales y fechas de exhibición de productos
    prods = conn.execute(
        "SELECT id, sku, status, first_exhibition_date, current_discount_pct FROM products"
    ).fetchall()
    balances = conn.execute(
        "SELECT product_id, location_id, qty_physical, qty_reserved FROM inventory_balances"
    ).fetchall()
    bal_by_prod: Dict[int, List[Tuple[int, float, float]]] = {}
    for b in balances:
        bal_by_prod.setdefault(int(b["product_id"]), []).append(
            (int(b["location_id"]), float(b["qty_physical"]), float(b["qty_reserved"]))
        )

    cedis_id = loc_ids["CEDIS"]
    floor_loc_ids = {
        loc_ids["PC_PISO"],
        loc_ids["COL_PISO"],
        loc_ids["PLA_PISO"],
        loc_ids["CC_PISO"],
    }

    rows: List[Tuple[Any, ...]] = []
    # 95 días hacia atrás hasta hoy
    for day_offset in range(-94, 1):
        snap_dt = base_dt + timedelta(days=day_offset)
        snap_str = snap_dt.strftime("%Y-%m-%d")
        days_ago = -day_offset

        for p in prods:
            pid = int(p["id"])
            sku = p["sku"]
            if p["status"] in ("Candidato", "Baja", "Sin definir"):
                continue
            first_exh = p["first_exhibition_date"]
            base_disc = float(p["current_discount_pct"] or 20.0)

            # Simular 2+ cambios de descuento en los últimos 95 días para sensibilidad al precio
            disc = base_disc
            if sku in ("ARMMAR-UNIF-3P2P", "SILLA-OVA-BEI", "YO1PZURSA07RM", "SILLA-PORTOFINO-ROB"):
                if 35 <= days_ago <= 64:
                    disc = 30.0
                elif 65 <= days_ago <= 94:
                    disc = 20.0
                else:
                    disc = 20.0
            elif sku in ("CVVSALLEXPROL", "MOBBURPLAPAR"):
                disc = 40.0 if days_ago > 15 else 45.0

            for loc_id, phys, resv in bal_by_prod.get(pid, []):
                # Si es piso y aún no llegaba a su fecha de primera exhibición, omitir
                if loc_id in floor_loc_ids and first_exh and snap_str < first_exh:
                    continue

                q_phys = phys
                q_resv = resv
                # Simular días en quiebre real en Top (SILLA-LIVE-NEG y GALARDI-MOD-BEI)
                if loc_id == cedis_id:
                    if sku == "SILLA-LIVE-NEG" and 12 <= days_ago <= 21:
                        q_phys, q_resv = 0.0, 0.0
                    elif sku == "GALARDI-MOD-BEI" and 40 <= days_ago <= 44:
                        q_phys, q_resv = 0.0, 0.0

                rows.append((snap_str, pid, loc_id, q_phys, q_resv, disc))

    conn.executemany(
        """
        INSERT OR IGNORE INTO daily_snapshots (
            snapshot_date, product_id, location_id, qty_physical, qty_reserved, discount_pct
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        rows,
    )


def _seed_operational_records(
    conn: sqlite3.Connection,
    prod_ids: Dict[str, int],
    store_ids: Dict[str, int],
    user_ids: Dict[str, int],
    now: str,
    base_dt: date,
) -> None:
    """Agrega notificaciones sin stock, comentarios/tareas, vistas por rol, un lote previo y auditoría inicial."""
    if conn.execute("SELECT COUNT(*) AS c FROM stockout_notifications").fetchone()["c"] == 0:
        conn.executemany(
            """
            INSERT INTO stockout_notifications (product_id, store_id, qty_requested, customer_note, reported_by, resolved, created_at)
            VALUES (?, ?, ?, ?, ?, 0, ?)
            """,
            [
                (prod_ids["SILLA-LIVE-NEG"], store_ids["PC"], 8, "Cliente pidió juego de 8 sillas Live para entrega inmediata", "tienda_pc", now),
                (prod_ids["GALARDI-MOD-BEI"], store_ids["COL"], 1, "Cliente interesado en Galardi Beige sin disponible en CEDIS", "tienda_col", now),
            ],
        )

    if conn.execute("SELECT COUNT(*) AS c FROM comments_tasks").fetchone()["c"] == 0:
        conn.executemany(
            """
            INSERT INTO comments_tasks (
                product_id, entry_type, text, author_id, author_name,
                assignee_id, assignee_name, due_date, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    prod_ids["ATXBUFBALSPHA"],
                    "tarea",
                    "Confirmar con Hangkai estatus real de OC-2025-0912-V90 vencida hace más de 90 días",
                    user_ids["direccion"],
                    "Santiago Torres",
                    user_ids["compras"],
                    "Mariana López",
                    _date_offset(base_dt, 3),
                    "abierta",
                    now,
                    now,
                ),
                (
                    prod_ids["KASSIA-MOD-GRIS"],
                    "tarea",
                    "Evaluar cancelación o reprogramación de OC-2026-0103 por sobrestock en CEDIS",
                    user_ids["compras"],
                    "Mariana López",
                    user_ids["direccion"],
                    "Santiago Torres",
                    _date_offset(base_dt, 5),
                    "abierta",
                    now,
                    now,
                ),
                (
                    prod_ids["SILLA-LIVE-NEG"],
                    "comentario",
                    "Proveedor confirmó embarque parcial; prioridad de recepción en almacén",
                    user_ids["compras"],
                    "Mariana López",
                    user_ids["almacen"],
                    "Jorge Castillo",
                    _date_offset(base_dt, 9),
                    "en_proceso",
                    now,
                    now,
                ),
            ],
        )

    if conn.execute("SELECT COUNT(*) AS c FROM discount_batches").fetchone()["c"] == 0:
        # 1 promoción anterior vigente/cerrada para mostrar "Resultado de promoción anterior"
        b_cur = conn.execute(
            """
            INSERT INTO discount_batches (
                name, batch_type, start_date, end_date, status, version,
                created_by, approved_by, reason, odoo_pricelist_ref, created_at, updated_at
            ) VALUES (?, 'programada', ?, ?, 'vigente', 1, 'comercial', 'comercial', ?, 'SANDBOX-PL-0000', ?, ?)
            """,
            (
                "Promoción ciclo anterior",
                _date_offset(base_dt, -30),
                _date_offset(base_dt, -1),
                "Ciclo promocional mensual regular",
                now,
                now,
            ),
        )
        bid = int(b_cur.lastrowid)
        conn.executemany(
            """
            INSERT INTO discount_batch_lines (
                batch_id, product_id, old_discount_pct, suggested_discount_pct,
                new_discount_pct, margin_after_pct, reason, line_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'activo')
            """,
            [
                (bid, prod_ids["ARMMAR-UNIF-3P2P"], 20.0, 25.0, 25.0, 50.6, "Impulso de rotación sin afectar margen",),
                (bid, prod_ids["CVVSALLEXPROL"], 35.0, 40.0, 40.0, 36.6, "Entrada a reloj de rezagados",),
                (bid, prod_ids["SILLA-OVA-BEI"], 20.0, 25.0, 25.0, 50.8, "Promoción mensual de comedores",),
            ],
        )

    if conn.execute("SELECT COUNT(*) AS c FROM saved_views").fetchone()["c"] == 0:
        default_views = [
            ("Vista Dirección — Control ejecutivo", None, "direccion", 1, {"blocks": ["producto", "inventario", "resurtido", "precio"], "filters": {}}),
            ("Vista Compras — Ciclo de resurtido", None, "compras", 1, {"blocks": ["producto", "venta", "inventario", "resurtido"], "filters": {}}),
            ("Vista Comercial — Exhibición y descuentos", None, "gerente_comercial", 1, {"blocks": ["producto", "exhibicion", "venta", "precio"], "filters": {}}),
            ("Vista Gerente de tienda — Mi piso", None, "gerente_tienda", 1, {"blocks": ["producto", "exhibicion", "venta", "inventario"], "filters": {}}),
            ("Solo rojos prioritarios", None, None, 0, {"blocks": ["producto", "inventario", "resurtido", "precio"], "filters": {"only_red": True}}),
        ]
        for vname, owner, role_scope, is_def, cfg in default_views:
            conn.execute(
                """
                INSERT INTO saved_views (name, owner_user_id, role_scope, is_default, config_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (vname, owner, role_scope, is_def, json.dumps(cfg, ensure_ascii=False), now, now),
            )

    if conn.execute("SELECT COUNT(*) AS c FROM audit_log").fetchone()["c"] == 0:
        record_audit(
            conn,
            user={"id": user_ids["admin"], "username": "admin", "role": "administrador"},
            entity_type="system",
            field_name="seed_inicial",
            old_value="",
            new_value="catalogo_inicial_creata",
            reason="Inicialización de entorno sandbox Panel Maestro CREATA",
        )


def seed_all(db_path: Optional[str | Path] = None) -> Dict[str, Any]:
    """Inicializa el esquema y siembra todos los datos de manera idempotente."""
    path = init_db(db_path)
    conn = get_connection(path)
    try:
        now = now_iso()
        base_dt = datetime.strptime(today_iso(), "%Y-%m-%d").date()

        store_ids, loc_ids = _seed_stores_and_locations(conn, now)
        user_ids = _seed_users_and_delegates(conn, store_ids, now, base_dt)
        _seed_parameters(conn, now)
        subcat_ids, sup_ids = _seed_taxonomy_and_suppliers(conn, now)
        prod_ids = _seed_products(conn, subcat_ids, sup_ids, now, base_dt)
        from db import backfill_creata_categories
        backfill_creata_categories(conn)
        _seed_inventory_and_pos(conn, prod_ids, sup_ids, store_ids, loc_ids, now, base_dt)
        _seed_sales_and_peaks(conn, prod_ids, store_ids, now, base_dt)
        _seed_daily_snapshots(conn, prod_ids, loc_ids, base_dt)
        _seed_operational_records(conn, prod_ids, store_ids, user_ids, now, base_dt)
        conn.commit()

        counts = {
            "db_path": str(path),
            "stores": conn.execute("SELECT COUNT(*) FROM stores").fetchone()[0],
            "locations": conn.execute("SELECT COUNT(*) FROM locations").fetchone()[0],
            "users": conn.execute("SELECT COUNT(*) FROM users").fetchone()[0],
            "parameters": conn.execute("SELECT COUNT(*) FROM parameters").fetchone()[0],
            "suppliers": conn.execute("SELECT COUNT(*) FROM suppliers").fetchone()[0],
            "products": conn.execute("SELECT COUNT(*) FROM products").fetchone()[0],
            "purchase_orders": conn.execute("SELECT COUNT(*) FROM purchase_orders").fetchone()[0],
            "sales_history": conn.execute("SELECT COUNT(*) FROM sales_history").fetchone()[0],
            "sales_peaks": conn.execute("SELECT COUNT(*) FROM sales_peaks").fetchone()[0],
            "daily_snapshots": conn.execute("SELECT COUNT(*) FROM daily_snapshots").fetchone()[0],
            "audit_log": conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0],
        }
        return counts
    finally:
        conn.close()


if __name__ == "__main__":
    summary = seed_all()
    print(json.dumps(summary, indent=2, ensure_ascii=False))
