"""Paquete de motores deterministas de cálculo para Panel Maestro CREATA.

Todos los umbrales, porcentajes, días y escalones se leen desde la tabla `parameters`
respetando la jerarquía de Regla 17.11 (proveedor / subcategoría / categoría > global).
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from db import get_param, load_parameters_map, now_iso, today_iso

_AUX_LOCK = threading.Lock()
_AUX_ENSURED_DBS: set = set()
_AUX_PARAM_KEYS = frozenset()

# Parámetros auxiliares de semáforo, análisis comercial y estacionalidad que completan
# el catálogo editable en Configuración (PM Sec. 8, 9.4, 9.8, 15, 21.5).
AUXILIARY_PARAMETERS: List[Tuple[str, str, str, str, str, str, str, str]] = [
    ("semaphore_availability_amber_days", "global", "*", "30", "int", "Semáforo disponibilidad — margen ámbar", "Días de margen mínimo hasta la próxima llegada para mantener disponibilidad en verde.", "días"),
    ("semaphore_excess_red_days", "global", "*", "240", "int", "Semáforo exceso — umbral rojo", "Cobertura mayor a estos días marca exceso en rojo (120 a 240 es ámbar).", "días"),
    ("semaphore_floor_amber_days", "global", "*", "60", "int", "Semáforo días en piso sin venta — ámbar", "Días en piso sin venta a partir de los cuales el semáforo pasa a ámbar.", "días"),
    ("semaphore_margin_green_pct", "global", "*", "40.0", "float", "Semáforo margen Maestra — verde", "Margen sobre costo proveedor mínimo para estar en verde en Exhibición Maestra.", "%"),
    ("semaphore_budget_amber_pct", "global", "*", "80.0", "float", "Semáforo presupuesto — umbral ámbar", "Porcentaje de presupuesto usado a partir del cual pasa a ámbar (excedido >100% es rojo).", "%"),
    ("semaphore_trial_amber_pct", "global", "*", "60.0", "float", "Semáforo prueba — umbral rojo", "Porcentaje mínimo del promedio de subcategoría al cierre de prueba antes de marcar rojo.", "%"),
    ("semaphore_repair_amber_days", "global", "*", "15", "int", "Semáforo reparaciones — umbral ámbar", "Días en reparación a partir de los cuales el indicador pasa a ámbar.", "días"),
    ("arrival_alert_horizon_days", "global", "*", "15", "int", "Horizonte alerta llegadas próximas", "Días hacia adelante para alertar llegadas de mercancía a comercial y gerentes.", "días"),
    ("trial_extension_days", "global", "*", "30", "int", "Extensión de prueba", "Días adicionales sugeridos si un producto en Prueba no alcanza el umbral.", "días"),
    ("new_product_inheritance_days", "global", "*", "60", "int", "Días de herencia de producto nuevo", "Días durante los cuales un producto nuevo hereda la demanda del producto que sustituye.", "días"),
    ("performance_min_months_promesa", "global", "*", "6", "int", "Meses mínimos para salir de Promesa", "Meses de historia requeridos para clasificar desempeño en Estrella/Vaca/Joya/Lastre.", "meses"),
    ("performance_min_cost_mxn", "global", "*", "1.0", "float", "Costo mínimo para clasificar desempeño", "Productos con costo igual o menor a este monto quedan Sin clasificar.", "MXN"),
    ("analysis_min_floor_days", "global", "*", "60", "int", "Análisis comercial — días mínimos en piso", "Mínimo de días en piso para emitir diagnóstico distinto a Sin datos suficientes.", "días"),
    ("analysis_stockout_days_threshold", "global", "*", "15", "int", "Análisis comercial — días en quiebre", "Días sin existencia en 6 meses para detectar Limitado por existencia.", "días"),
    ("analysis_drop_vs_cat_pp", "global", "*", "20.0", "float", "Análisis comercial — caída contra categoría", "Puntos porcentuales por debajo de la subcategoría para marcar Cae contra la categoría.", "pp"),
    ("analysis_displacement_drop_pct", "global", "*", "25.0", "float", "Análisis comercial — caída por desplazamiento", "Caída porcentual coincidente con entrada de un nuevo modelo de la misma subcategoría.", "%"),
    ("analysis_price_effect_pct", "global", "*", "20.0", "float", "Análisis comercial — efecto de precio", "Variación porcentual corregida en ventana 60d antes/después para marcar Sensible al precio.", "%"),
    ("analysis_price_window_days", "global", "*", "60", "int", "Análisis comercial — ventana efecto de precio", "Días antes y después de un cambio de precio/descuento para medir su efecto.", "días"),
    ("analysis_high_confidence_days", "global", "*", "90", "int", "Análisis comercial — días para confianza alta", "Días en piso acumulados necesarios para otorgar confianza alta al diagnóstico.", "días"),
    ("analysis_short_max_words", "global", "*", "20", "int", "Análisis comercial — máximo palabras frase corta", "Límite de palabras para la frase corta en la tabla.", "palabras"),
    ("analysis_full_max_sentences", "global", "*", "3", "int", "Análisis comercial — máximo frases análisis completo", "Límite de frases para el análisis completo en la ficha.", "frases"),
    ("monthly_summary_findings_count", "global", "*", "5", "int", "Resumen mensual — número de hallazgos", "Cantidad de hallazgos con cifras y recomendación en el resumen mensual.", "hallazgos"),
    ("simulator_conservative_delta_pp", "global", "*", "-5.0", "float", "Simulador — ajuste escenario conservador", "Puntos porcentuales aplicados al crecimiento esperado en escenario conservador.", "pp"),
    ("simulator_optimistic_delta_pp", "global", "*", "5.0", "float", "Simulador — ajuste escenario optimista", "Puntos porcentuales aplicados al crecimiento esperado en escenario optimista.", "pp"),
    ("seasonality_default_indices", "global", "*", '{"1":0.96,"2":1.03,"3":0.92,"4":0.86,"5":0.88,"6":0.94,"7":0.90,"8":0.97,"9":0.71,"10":0.97,"11":1.80,"12":1.05}', "json", "Índices de estacionalidad por mes", "Índices mensuales de estacionalidad Ene–Dic (PM Sec. 9.4) usados cuando no hay 24 meses completos.", "índice"),
    ("stockout_notice_demand_weight", "global", "*", "1.0", "float", "Peso de notificación sin stock", "Unidades que suma a la demanda cada notificación de producto sin stock registrada en tienda.", "unidades"),
    ("stockout_notice_window_days", "global", "*", "30", "int", "Ventana de notificación sin stock", "Días recientes en los que cuentan las notificaciones manuales de producto sin stock.", "días"),
    ("new_product_fair_windows_dates", "global", "*", '[["02-15","03-31"],["08-15","09-30"]]', "json", "Fechas exactas ventanas post-feria", "Dos ventanas MM-DD posteriores a las ferias de febrero y agosto para reserva de novedades.", "fechas"),
    ("sensitivity_step_pp", "global", "*", "5.0", "float", "Paso de descuento para sensibilidad", "Incremento en puntos porcentuales de descuento sobre el cual se normaliza la sensibilidad.", "pp"),
    ("dynamic_window_days", "global", "*", "30", "int", "Ventana de evaluación descuentos dinámicos", "Días de venta real contra esperada para ajustes dinámicos semanales.", "días"),
    ("healthy_rotation_window_days", "global", "*", "90", "int", "Ventana de rotación sana", "Días de venta real contra esperada para definir rotación sana.", "días"),
    ("sell_through_windows_days", "global", "*", "[30, 60, 90]", "json", "Ventanas de venta sobre recibido", "Ventanas en días para el indicador sell-through en ficha de producto.", "días"),
    ("aging_buckets_days", "global", "*", "[90, 180, 365]", "json", "Tramos de antigüedad de inventario", "Cortes en días para el reporte de antigüedad (0-90, 91-180, 181-365, >365).", "días"),
    ("commercial_analysis_stock_boost_pct", "global", "*", "15.0", "float", "Ajuste resurtido — Limitado por existencia", "Porcentaje de refuerzo al nivel objetivo cuando el análisis marca Limitado por existencia.", "%"),
    ("commercial_analysis_discount_damp_pct", "global", "*", "20.0", "float", "Ajuste resurtido — Depende del descuento", "Porcentaje de reducción al nivel objetivo cuando el análisis marca Depende del descuento.", "%"),
    ("imported_freight_components_pct", "global", "*", '{"flete_maritimo":45.0,"arancel":25.0,"agente_aduanal":15.0,"logistica_nacional":15.0}', "json", "Desglose de gastos de traída importados", "Distribución porcentual (suma 100%) de los gastos de traída en importados (55% sobre mercancía): flete marítimo, arancel, agente aduanal y logística nacional.", "%"),
    ("unexhibited_amber_days", "global", "*", "30", "int", "Días sin exhibirse — umbral ámbar", "Días en almacén con existencia y sin piso para marcar ámbar y proponer intercambio.", "días"),
    ("unexhibited_red_days", "global", "*", "60", "int", "Días sin exhibirse — umbral rojo", "Días en almacén con existencia y sin piso para marcar rojo y mostrar botón Exhibir.", "días"),
    ("floor_counter_boot_date", "global", "*", "2026-12-12", "str", "Fecha de arranque del contador sin exhibir", "Fecha inicial del contador de días en almacén sin exhibirse para productos sin historia previa.", "fecha"),
]


def _db_identity(conn: sqlite3.Connection) -> str:
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
        return str(row[2] or ":memory:") if row else ":memory:"
    except Exception:
        return ":memory:"


def ensure_engine_parameters(conn: sqlite3.Connection) -> None:
    """Inserta de forma idempotente los parámetros auxiliares solo si faltan (cero escrituras si ya existen)."""
    db_id = _db_identity(conn)
    if db_id != ":memory:":
        with _AUX_LOCK:
            if db_id in _AUX_ENSURED_DBS:
                return

    existing_keys = {
        r[0]
        for r in conn.execute("SELECT param_key FROM parameters WHERE scope_type = 'global'").fetchall()
    }
    missing = [p for p in AUXILIARY_PARAMETERS if p[0] not in existing_keys]
    if missing:
        now = now_iso()
        conn.executemany(
            """
            INSERT OR IGNORE INTO parameters (
                param_key, scope_type, scope_value, value_text, value_type,
                label, description, unit, editable_by, updated_by, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'direccion', 'sistema', ?)
            """,
            [(k, st, sv, vt, vtp, lbl, desc, unit, now) for k, st, sv, vt, vtp, lbl, desc, unit in missing],
        )

    if db_id != ":memory:":
        with _AUX_LOCK:
            _AUX_ENSURED_DBS.add(db_id)


class ParamResolver:
    """Resolvedor jerárquico de parámetros (Regla 17.11) con soporte de overrides en memoria."""

    def __init__(self, params_map: Dict[str, Dict[str, Any]], overrides: Optional[Dict[str, Any]] = None):
        self.params_map = params_map
        self.overrides = overrides or {}

    def __call__(
        self,
        key: str,
        *,
        category: Optional[str] = None,
        top_subcategory: Optional[str] = None,
        supplier: Optional[str] = None,
        default: Any = None,
    ) -> Any:
        # Overrides en memoria (para simulador o vista previa de parámetro)
        if key in self.overrides:
            ov = self.overrides[key]
            if isinstance(ov, dict) and "__scoped__" in ov:
                scope_type = ov["scope_type"]
                scope_value = ov["scope_value"]
                if scope_type == "supplier" and supplier == scope_value:
                    return ov["value"]
                if scope_type == "top_subcategory" and top_subcategory == scope_value:
                    return ov["value"]
                if scope_type == "category" and category == scope_value:
                    return ov["value"]
                if scope_type == "global":
                    # Respeta overrides más específicos ya existentes en BD
                    if supplier and supplier in self.params_map.get(key, {}).get("supplier", {}):
                        return self.params_map[key]["supplier"][supplier]
                    if top_subcategory and top_subcategory in self.params_map.get(key, {}).get("top_subcategory", {}):
                        return self.params_map[key]["top_subcategory"][top_subcategory]
                    if category and category in self.params_map.get(key, {}).get("category", {}):
                        return self.params_map[key]["category"][category]
                    return ov["value"]
            else:
                return ov

        val = get_param(
            self.params_map,
            key,
            category=category,
            top_subcategory=top_subcategory,
            supplier=supplier,
            default=default,
        )
        return val


def load_param_resolver(
    conn: sqlite3.Connection,
    overrides: Optional[Dict[str, Any]] = None,
) -> ParamResolver:
    ensure_engine_parameters(conn)
    pmap = load_parameters_map(conn)
    return ParamResolver(pmap, overrides=overrides)


def parse_date(val: Optional[str]) -> Optional[date]:
    if not val:
        return None
    try:
        return date.fromisoformat(str(val)[:10])
    except ValueError:
        return None


def get_as_of_date(conn: Optional[sqlite3.Connection] = None) -> date:
    """Devuelve la fecha de corte operativa (coherente con `today_iso()` o último snapshot/venta)."""
    today_dt = parse_date(today_iso()) or date.today()
    return today_dt


def shift_year_month(year: int, month: int, delta_months: int) -> Tuple[int, int]:
    total = year * 12 + (month - 1) + delta_months
    return total // 12, (total % 12) + 1


def ym_str(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def compute_product_costs(
    product: Dict[str, Any],
    supplier: Dict[str, Any],
    params: ParamResolver,
) -> Dict[str, Any]:
    """Calcula costo de proveedor, gastos de traída y costo puesto en CEDIS (PM Sec. 9.4 p. 13).

    Importante:
    - Nacional: `cost` es costo de proveedor; `landed_cost = cost * (1 + freight_pct/100)`.
    - Importado: el costo registrado del producto YA incluye gastos de traída (55% sobre mercancía);
      no se vuelve a sumar al margen, pero se separa en `merchandise_cost = cost / (1 + freight_pct/100)`
      y `freight_cost = cost - merchandise_cost` para el calendario de pagos.
    - Proveedores con `origin=NULL` o `supplier_type='Servicio'` o `freight_pct=NULL` se manejan
      sin inventar datos certificados (usan respaldo configurable y se marcan `freight_pct_uncertified=True`).
    """
    cat = product.get("category")
    sup_name = supplier.get("name")
    origin_raw = supplier.get("origin")
    origin = origin_raw if origin_raw in ("nacional", "importado") else "nacional"
    sup_type = supplier.get("supplier_type") or "Producto"
    raw_cost = float(product.get("cost") or 0.0)
    list_price = float(product.get("list_price") or 0.0)

    if sup_type == "Servicio":
        default_fpct = 0.0
    elif origin == "importado":
        default_fpct = float(params("default_freight_pct_importado", category=cat, supplier=sup_name))
    else:
        default_fpct = float(params("default_freight_pct_nacional", category=cat, supplier=sup_name))

    has_explicit_fpct = supplier.get("freight_pct") is not None
    freight_pct = float(supplier["freight_pct"]) if has_explicit_fpct else default_fpct
    freight_cert_flag = supplier.get("freight_certified")
    freight_pct_uncertified = (
        (not has_explicit_fpct)
        or (freight_cert_flag is not None and not bool(freight_cert_flag))
        or (freight_cert_flag is None and not _is_field_certified(supplier.get("certified_fields_json"), "freight_pct"))
    )

    if origin == "importado":
        landed_cost = raw_cost
        merchandise_cost = raw_cost / (1.0 + freight_pct / 100.0) if freight_pct >= 0 else raw_cost
        freight_amount = landed_cost - merchandise_cost
        supplier_cost_for_margin = raw_cost  # PM p. 13: ya incluye traída, no se suma de nuevo
    else:
        supplier_cost_for_margin = raw_cost
        merchandise_cost = raw_cost
        freight_amount = raw_cost * (freight_pct / 100.0)
        landed_cost = raw_cost + freight_amount

    markup = (list_price / supplier_cost_for_margin) if supplier_cost_for_margin > 0 else 0.0
    return {
        "origin": origin_raw or origin,
        "origin_raw": origin_raw,
        "freight_pct": round(freight_pct, 2),
        "freight_pct_uncertified": freight_pct_uncertified,
        "supplier_cost": round(supplier_cost_for_margin, 2),
        "merchandise_cost": round(merchandise_cost, 2),
        "freight_cost": round(freight_amount, 2),
        "landed_cost": round(landed_cost, 2),
        "list_price": round(list_price, 2),
        "markup": round(markup, 2),
    }


def compute_margin_pct(list_price: float, discount_pct: float, cost: float) -> float:
    """Margen = (Precio neto sin IVA - costo sin IVA) / Precio neto sin IVA * 100."""
    net_price = list_price * (1.0 - discount_pct / 100.0)
    if net_price <= 0:
        return 0.0
    return ((net_price - cost) / net_price) * 100.0


def _is_field_certified(certified_json: Optional[str], field: str) -> bool:
    if not certified_json:
        return False
    try:
        data = json.loads(certified_json) if isinstance(certified_json, str) else certified_json
        return bool(data.get(field))
    except Exception:
        return False


def json_list(val: Any) -> List[Any]:
    if val is None:
        return []
    if isinstance(val, list):
        return val
    if isinstance(val, str):
        try:
            parsed = json.loads(val)
            return parsed if isinstance(parsed, list) else []
        except Exception:
            return []
    return []


def json_dict(val: Any) -> Dict[str, Any]:
    if val is None:
        return {}
    if isinstance(val, dict):
        return val
    if isinstance(val, str):
        try:
            parsed = json.loads(val)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}
