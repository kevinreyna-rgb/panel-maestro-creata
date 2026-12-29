"""Paquete de motores deterministas de cálculo para Panel Maestro CREATA.

Todos los umbrales, porcentajes, días y escalones se leen desde la tabla `parameters`
respetando la jerarquía de Regla 17.11 (proveedor / subcategoría / categoría > global).
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

from db import get_param, load_parameters_map, now_iso, today_iso

_AUX_LOCK = threading.Lock()
_AUX_ENSURED_DBS: set = set()

# Categorías únicas CREATA (Complemento 22 dic 2026 — DOC 4 Sec. 1 y 5.3)
CREATA_CATEGORIES: Tuple[str, ...] = (
    "TOP",
    "EXMAE",
    "LINE",
    "NEW",
    "DESCON",
    "SPEC",
    "PROJECT",
    "SERV",
    "TALLER",
    "ARCHIVADO",
)

CREATA_CATEGORY_LABELS: Dict[str, str] = {
    "TOP": "Ganadores",
    "EXMAE": "Exhibición maestra",
    "LINE": "De línea",
    "NEW": "Nuevo en evaluación",
    "DESCON": "Descontinuado",
    "SPEC": "Especial",
    "PROJECT": "Proyecto",
    "SERV": "Servicios",
    "TALLER": "Materia prima de taller",
    "ARCHIVADO": "Archivado",
}

MANUAL_FIXED_CATEGORIES: FrozenSet[str] = frozenset({"SPEC", "PROJECT", "SERV", "TALLER"})
ONBOARDING_CATEGORIES: Tuple[str, ...] = ("NEW", "SPEC", "PROJECT", "SERV", "TALLER")
DIRECCION_APPROVAL_CATEGORIES: FrozenSet[str] = frozenset({"TOP", "EXMAE"})
PANEL_EXCLUDED_CATEGORIES: FrozenSet[str] = frozenset({"TALLER", "SERV", "ARCHIVADO"})
STORE_STATS_EXCLUDED_CATEGORIES: FrozenSet[str] = frozenset({"PROJECT", "TALLER", "SERV", "ARCHIVADO"})
NO_REORDER_CATEGORIES: FrozenSet[str] = frozenset({"NEW", "DESCON", "SPEC", "PROJECT", "TALLER", "SERV", "ARCHIVADO"})
NO_EXHIBITION_CATEGORIES: FrozenSet[str] = frozenset({"SPEC", "PROJECT", "TALLER", "SERV", "ARCHIVADO"})
NO_DISCOUNT_CATEGORIES: FrozenSet[str] = frozenset({"NEW", "SPEC", "PROJECT", "TALLER", "SERV", "ARCHIVADO"})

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
    # Complemento 15 dic / Complemento 2: Análisis de inventario, bodega confiable y Sección 14 (todos editables)
    ("store_warehouse_reliable_by_store", "global", "*", '{"PC": false, "COL": false, "PLA": false, "CC": false}', "json", "Bodega de tienda confiable (por tienda)", "Si está en No (false), piso y bodega de esa tienda se suman como exhibidos y no suman en Salas/Comedores/Recámaras. Dirección lo activa por tienda.", "bool/tienda"),
    ("inv_analysis_slow_vigilar_days", "global", "*", "100", "int", "Análisis inventario — lento en tienda (Vigilar)", "Días en tienda sin venta a partir de los cuales un producto es lento (100 a 149: Vigilar).", "días"),
    ("inv_analysis_slow_remate_days", "global", "*", "150", "int", "Análisis inventario — lento en tienda (Remate o Sale)", "Días en tienda sin venta a partir de los cuales se sugiere Remate en tienda o Sale.", "días"),
    ("inv_analysis_slow_200_days", "global", "*", "200", "int", "Análisis inventario — escalón 50% por días sin venta", "Días sin venta en tienda o en red a partir de los cuales aplica 50% de descuento sugerido.", "días"),
    ("inv_analysis_new_store_days", "global", "*", "100", "int", "Análisis inventario — tienda nueva (sin lentos)", "Una tienda con menos de estos días de abierta no genera productos lentos (sí recibe entradas).", "días"),
    ("inv_analysis_new_store_ref_months", "global", "*", "12", "int", "Análisis inventario — meses tienda sin historia completa", "Tiendas con menos de estos meses usan el mayor entre su dato y el porcentaje de su tienda de referencia.", "meses"),
    ("inv_analysis_new_store_ref_pct", "global", "*", "70.0", "float", "Análisis inventario — % tienda de referencia", "Porcentaje del dato de la tienda de referencia aplicado a tiendas nuevas (<12 meses).", "%"),
    ("inv_analysis_move_min_sales_12m", "global", "*", "3", "int", "Análisis inventario — mínimo ventas otra tienda para mover", "Piezas vendidas en 12 meses en otra tienda permitida (sin exhibición ahí) para sugerir mover en lugar de rematar.", "piezas"),
    ("inv_analysis_return_cedis_min_sales_12m", "global", "*", "6", "int", "Análisis inventario — mínimo ventas red para regresar a CEDIS", "Piezas vendidas en red en 12 meses para categorías entregadas desde CEDIS que activan Regresa a CEDIS (Sec. 14).", "piezas"),
    ("inv_analysis_return_same_store_cooldown_days", "global", "*", "90", "int", "Análisis inventario — bloqueo regreso a misma tienda", "Días durante los cuales una pieza regresada de una tienda no se vuelve a sugerir para esa misma tienda (Sec. 14).", "días"),
    ("inv_analysis_return_unexhibited_cooldown_days", "global", "*", "60", "int", "Análisis inventario — exclusión Almacén sin exhibir tras regreso", "Días durante los cuales una pieza regresada a CEDIS no aparece en Almacén sin exhibir (Sec. 14).", "días"),
    ("inv_analysis_recent_arrival_days", "global", "*", "60", "int", "Análisis inventario — ventana recién llegado", "Días de edad máxima sin venta para clasificar como recién llegado (0% descuento; primero se exhibe).", "días"),
    ("inv_analysis_rotates_no_display_cov_months", "global", "*", "4.0", "float", "Análisis inventario — cobertura máxima Rota sin exhibir", "Cobertura en meses igual o menor con venta en 12m para clasificar en 'Rota sin exhibir' (no urge).", "meses"),
    ("inv_analysis_winners_top_n", "global", "*", "60", "int", "Análisis inventario — número de modelos ganadores", "Cantidad de modelos de mueble con más piezas vendidas en 12 meses en Ganadores por tienda.", "modelos"),
    ("inv_analysis_winner_missing_min_sales", "global", "*", "6", "int", "Análisis inventario — umbral 'vende y no está exhibido'", "Piezas vendidas en 12m en una tienda con 0 piezas exhibidas para marcar 'vende y no está exhibido'.", "piezas"),
    ("inv_analysis_winner_slow_min_model_sales", "global", "*", "20", "int", "Análisis inventario — venta mínima del modelo para 'rota poco'", "Piezas vendidas en 12m por el modelo en red para evaluar 'rota poco' en tiendas con exhibición.", "piezas"),
    ("inv_analysis_winner_slow_max_share_pct", "global", "*", "10.0", "float", "Análisis inventario — participación máxima 'rota poco'", "Porcentaje menor al cual una tienda con piezas exhibidas se marca como 'rota poco'.", "%"),
    ("inv_analysis_incoherent_po_cov_months", "global", "*", "12.0", "float", "Análisis inventario — cobertura orden sin coherencia", "Cobertura en meses superior a este umbral con piezas por llegar marca Orden sin coherencia.", "meses"),
    ("inv_analysis_no_discount_min_sales_12m", "global", "*", "6", "int", "Análisis inventario — venta mínima 'No descontar'", "Piezas vendidas en 12 meses mínimas junto con cobertura baja para entrar a 'No descontar'.", "piezas"),
    ("inv_analysis_no_discount_max_cov_months", "global", "*", "2.0", "float", "Análisis inventario — cobertura máxima 'No descontar'", "Cobertura en meses estrictamente menor para entrar a la lista 'No descontar'.", "meses"),
    ("inv_analysis_cov_disc_30_months", "global", "*", "4.0", "float", "Análisis inventario — cobertura para 30%", "Cobertura mayor a estos meses con venta en 12m sugiere 30% de descuento.", "meses"),
    ("inv_analysis_cov_disc_35_months", "global", "*", "8.0", "float", "Análisis inventario — cobertura para 35%", "Cobertura mayor a estos meses con venta en 12m sugiere 35% de descuento.", "meses"),
    ("inv_analysis_cov_disc_40_months", "global", "*", "12.0", "float", "Análisis inventario — cobertura para 40%", "Cobertura mayor a estos meses con venta en 12m sugiere 40% de descuento.", "meses"),
    ("inv_analysis_min_price_cost_ratio", "global", "*", "1.2", "float", "Análisis inventario — relación mínima precio/costo", "Si precio de lista falta o es menor a esta relación sobre el costo, se marca 'Revisar precio'.", "x"),
    ("inv_analysis_max_discount_pct", "global", "*", "60.0", "float", "Análisis inventario — tope de descuento", "Tope máximo de descuento sugerido y permitido en múltiplos de 5.", "%"),
    ("inv_analysis_discount_multiple", "global", "*", "5", "int", "Análisis inventario — múltiplo de descuento", "Todo descuento sugerido, programado o mostrado va en múltiplos de este valor (5%).", "%"),
    # Complemento Sesión de Compra por Categoría (todos configurables; cero valores fijos en código)
    ("purchase_review_weekday", "global", "*", "lunes", "str", "Sesión de compra — día de revisión", "Día de la semana programado para revisar la categoría (lunes a domingo; configurable por categoría).", "día"),
    ("purchase_review_responsible", "global", "*", "", "str", "Sesión de compra — responsable", "Usuario o nombre responsable de la sesión de compra (configurable por categoría).", "usuario"),
    ("purchase_qty_tolerance_pct", "global", "*", "25.0", "float", "Sesión de compra — tolerancia sobre sugerido", "Porcentaje máximo sobre la cantidad sugerida antes de mostrar advertencia de exceso.", "%"),
    ("purchase_discard_reasons", "global", "*", '["ya viene en camino","esperar","descontinuar","negociar","otro"]', "json", "Sesión de compra — motivos de no compra", "Lista corta configurable de motivos al no seleccionar o descartar una línea.", "lista"),
    ("purchase_max_coverage_months", "global", "*", "4.0", "float", "Sesión de compra — umbral cobertura máxima", "Meses de cobertura tras compra a partir de los cuales se advierte sobrestock.", "meses"),
    ("purchase_min_coverage_months", "global", "*", "1.5", "float", "Sesión de compra — cobertura mínima (línea roja)", "Meses de cobertura por debajo de los cuales una línea con sugerido se considera línea roja.", "meses"),
    ("supplier_po_merge_window_days", "global", "*", "7", "int", "Ventana de corte para fusionar OC en borrador", "Días desde la creación de una OC en borrador del proveedor para ofrecer sumar líneas de otra categoría.", "días"),
    ("purchase_iva_rate", "global", "*", "0.16", "float", "Tasa de IVA para costo de compra", "Tasa de IVA usada para mostrar el costo con IVA por separado en sesiones de compra.", "proporción"),
    # Complemento 22 dic 2026 (DOC 4 — categorización de productos y ciclo DESCON; todos editables)
    ("cat_project_min_share_pct", "global", "*", "80.0", "float", "Categorización PROJECT — % venta proyecto mínimo", "Porcentaje mínimo de piezas vendidas en proyecto (nunca en tienda, <=1 recepción) para clasificar como PROJECT.", "%"),
    ("cat_project_max_receipts", "global", "*", "1", "int", "Categorización PROJECT — máximo recepciones", "Número máximo de recepciones para clasificar un producto como PROJECT.", "recepciones"),
    ("cat_archive_no_sale_months", "global", "*", "12", "int", "Categorización ARCHIVADO — meses sin venta", "Meses sin venta limpia (con 0 existencia y 0 por llegar) para clasificar como ARCHIVADO.", "meses"),
    ("cat_descon_min_age_days", "global", "*", "150", "int", "Categorización DESCON — días mínimos desde entrada", "Días mínimos desde la primera entrada (con existencia y 0 venta en 12 meses) para clasificar como DESCON.", "días"),
    ("cat_descon_no_sale_months", "global", "*", "12", "int", "Categorización DESCON — meses sin venta", "Ventana en meses sin venta para pasar a DESCON cuando tiene existencia y antigüedad suficiente.", "meses"),
    ("cat_spec_max_folios", "global", "*", "2", "int", "Categorización SPEC — máximo folios históricos", "Número máximo de folios de venta históricos (0 existencia, 0 por llegar, nunca exhibido) para clasificar como SPEC.", "folios"),
    ("cat_spec_max_receipts", "global", "*", "1", "int", "Categorización SPEC — máximo recepciones", "Número máximo de recepciones para clasificar como SPEC.", "recepciones"),
    ("cat_new_max_age_days", "global", "*", "60", "int", "Categorización NEW — días máximos desde primera entrada", "Días máximos desde la primera recepción para mantener un producto en evaluación (NEW).", "días"),
    ("cat_new_max_units_sold", "global", "*", "3", "int", "Categorización NEW — piezas máximas vendidas", "Máximo estricto de piezas vendidas (< umbral) dentro de la ventana de prueba para seguir en NEW.", "piezas"),
    ("cat_top_cum_units_pct", "global", "*", "60.0", "float", "Categorización TOP — % acumulado de piezas", "Porcentaje acumulado de piezas vendidas en 12 meses por categoría para incluir modelos en TOP.", "%"),
    ("cat_top_min_model_units_12m", "global", "*", "12", "int", "Categorización TOP — mínimo piezas/año por modelo", "Piezas mínimas vendidas en 12 meses por modelo para calificar como TOP.", "piezas/año"),
    ("cat_top_min_models_per_cat", "global", "*", "2", "int", "Categorización TOP — mínimo modelos por categoría", "Límite inferior de modelos TOP por categoría.", "modelos"),
    ("cat_top_max_models_per_cat", "global", "*", "8", "int", "Categorización TOP — máximo modelos por categoría", "Límite superior de modelos TOP por categoría.", "modelos"),
    ("cat_top_min_sku_units_12m", "global", "*", "6", "int", "Categorización TOP — mínimo piezas 12m por clave", "Piezas mínimas vendidas en 12 meses por clave individual dentro de un modelo TOP.", "piezas"),
    ("cat_exmae_min_sale_months_12m", "global", "*", "4", "int", "Categorización EXMAE — meses distintos con venta", "Meses calendario distintos con venta en los últimos 12 meses para calificar como EXMAE.", "meses"),
    ("cat_exmae_min_units_12m", "global", "*", "6", "int", "Categorización EXMAE — piezas mínimas 12m", "Piezas mínimas vendidas en 12 meses para calificar como EXMAE.", "piezas"),
    ("cat_exmae_min_replenish_months_24m", "global", "*", "2", "int", "Categorización EXMAE — meses distintos con resurtido 24m", "Meses calendario distintos con recepción de compra en los últimos 24 meses (o piezas por llegar) para EXMAE.", "meses"),
    ("cat_recalc_day_of_month", "global", "*", "26", "int", "Categorización — día de recálculo mensual", "Día del mes en que corre el recálculo mensual de categorías propuestas.", "día"),
    ("cat_top_alert_coverage_days", "global", "*", "30", "int", "Categorización TOP — alerta cobertura crítica", "Días de cobertura por debajo de los cuales un producto TOP dispara alerta prioritaria.", "días"),
    ("descon_step_start_pct", "global", "*", "30.0", "float", "Ciclo DESCON — descuento inicial", "Descuento base al entrar a DESCON (sustituye el inicio en 40%; siempre múltiplos de 5).", "%"),
    ("descon_step_increment_pp", "global", "*", "5.0", "float", "Ciclo DESCON — incremento por escalón", "Puntos porcentuales que sube el descuento DESCON cada intervalo hasta el tope.", "pp"),
    ("descon_step_interval_days", "global", "*", "14", "int", "Ciclo DESCON — días por escalón", "Días (2 semanas) entre incrementos de 5 puntos en el ciclo DESCON (30/35/40/45/50% en 8 semanas).", "días"),
    ("descon_max_discount_pct", "global", "*", "50.0", "float", "Ciclo DESCON — tope de descuento", "Tope del ciclo DESCON antes de sugerir envío a outlet.", "%"),
    ("descon_outlet_wait_days_at_max", "global", "*", "14", "int", "Ciclo DESCON — espera en tope antes de outlet", "Días (2 semanas) en el tope de 50% sin agotarse para sugerir envío a outlet.", "días"),
    # Complemento 28 dic 2026 (DOC 5 — redistribución, display protegido, kit de camas y descuentos 14 pasos; todos editables)
    ("doc5_new_product_days", "global", "*", "60", "int", "DOC 5 — días producto nuevo en evaluación", "Productos con menos de estos días desde su primera disponibilidad se marcan como nuevos (sin descuento).", "días"),
    ("doc5_slow_days_accessories", "global", "*", "60", "int", "DOC 5 — días lento accesorios/cojines/plantas/macetas", "Días sin venta para iniciar descuento en accesorios decorativos, cojines, plantas y macetas.", "días"),
    ("doc5_slow_disc_accessories_step1", "global", "*", "20.0", "float", "DOC 5 — primer descuento accesorios", "Descuento inicial al cumplir plazo lento en accesorios (60 a 89 días).", "%"),
    ("doc5_slow_disc_accessories_step2", "global", "*", "30.0", "float", "DOC 5 — segundo descuento accesorios", "Descuento en accesorios al cumplir el segundo umbral (90 días).", "%"),
    ("doc5_slow_days_accessories_step2", "global", "*", "90", "int", "DOC 5 — días segundo escalón accesorios", "Días sin venta a partir de los cuales accesorios sube a 30% e inicia la espera del ciclo.", "días"),
    ("doc5_slow_days_decor", "global", "*", "90", "int", "DOC 5 — días lento decoración (lámparas/cuadros/espejos)", "Días sin venta para iniciar descuento en lámparas, cuadros y espejos.", "días"),
    ("doc5_slow_disc_decor_step1", "global", "*", "30.0", "float", "DOC 5 — primer descuento decoración", "Descuento inicial al cumplir plazo lento en decoración.", "%"),
    ("doc5_slow_days_furniture", "global", "*", "120", "int", "DOC 5 — días lento muebles/tapetes/blancos", "Días sin venta para iniciar descuento en salas, comedores, recámaras, exterior, mesas de sala, auxiliares, tapetes y blancos.", "días"),
    ("doc5_slow_disc_furniture_step1", "global", "*", "30.0", "float", "DOC 5 — primer descuento muebles", "Descuento inicial al cumplir plazo lento en muebles, tapetes y blancos.", "%"),
    ("doc5_cycle_wait_days", "global", "*", "50", "int", "DOC 5 — espera en 30% antes de subir escalones", "Días de espera en 30% antes de comenzar los incrementos quincenales de 5 puntos.", "días"),
    ("doc5_cycle_step_pp", "global", "*", "5.0", "float", "DOC 5 — incremento quincenal ciclo lento", "Puntos porcentuales que sube cada escalón tras la espera en 30%.", "pp"),
    ("doc5_cycle_step_days", "global", "*", "14", "int", "DOC 5 — días por escalón ciclo lento", "Días entre incrementos de 5 puntos (14 días = 2 semanas).", "días"),
    ("doc5_cycle_max_pct", "global", "*", "50.0", "float", "DOC 5 — tope ciclo automático antes de outlet", "Tope del ciclo progresivo antes de sugerir envío a outlet.", "%"),
    ("doc5_outlet_wait_days_at_max", "global", "*", "14", "int", "DOC 5 — días en 50% antes de sugerir outlet", "Días adicionales en el tope de 50% sin agotarse para sugerir envío a outlet.", "días"),
    ("doc5_liquidation_pct", "global", "*", "55.0", "float", "DOC 5 — descuento de liquidación", "Descuento de liquidación para descontinuados sin venta 12m o productos sin venta 24m.", "%"),
    ("doc5_global_cap_pct", "global", "*", "60.0", "float", "DOC 5 — tope global de descuento", "Tope máximo absoluto de descuento sugerido (múltiplos de 5).", "%"),
    ("doc5_exmae_cov_cap_pct", "global", "*", "35.0", "float", "DOC 5 — tope descuento EXMAE por cobertura", "Tope de descuento para productos EXMAE cuando la sugerencia proviene de exceso de cobertura (reglas 11-13).", "%"),
    ("doc5_cov_tier1_months", "global", "*", "4.0", "float", "DOC 5 — cobertura tramo 1", "Meses de cobertura superiores a este valor activan el tramo 1 de descuento por cobertura.", "meses"),
    ("doc5_cov_tier2_months", "global", "*", "8.0", "float", "DOC 5 — cobertura tramo 2", "Meses de cobertura superiores a este valor activan el tramo 2 de descuento por cobertura.", "meses"),
    ("doc5_cov_tier3_months", "global", "*", "12.0", "float", "DOC 5 — cobertura tramo 3", "Meses de cobertura superiores a este valor activan el tramo 3 de descuento por cobertura.", "meses"),
    ("doc5_cov_tier1_pct", "global", "*", "30.0", "float", "DOC 5 — descuento cobertura tramo 1", "Descuento sugerido por cobertura > tramo 1.", "%"),
    ("doc5_cov_tier2_pct", "global", "*", "35.0", "float", "DOC 5 — descuento cobertura tramo 2", "Descuento sugerido por cobertura > tramo 2.", "%"),
    ("doc5_cov_tier3_pct", "global", "*", "40.0", "float", "DOC 5 — descuento cobertura tramo 3", "Descuento sugerido por cobertura > tramo 3 (EXMAE queda topado a 35%).", "%"),
    ("doc5_top_excess_cov_months", "global", "*", "8.0", "float", "DOC 5 — alerta TOP con exceso de cobertura", "Meses de cobertura superiores a este umbral en productos TOP generan alerta sin aplicar descuento.", "meses"),
    ("doc5_move_min_other_store_units_12m", "global", "*", "3", "int", "DOC 5 — mínimo ventas 12m otra tienda para mover", "Piezas vendidas en 12m en otra tienda permitida para sugerir traslado en lugar de remate.", "piezas"),
    ("doc5_return_cedis_min_annual_units", "global", "*", "6", "int", "DOC 5 — mínimo venta anual red para regreso a CEDIS", "Piezas vendidas anuales en red para regresar a CEDIS en categorías entregadas desde CEDIS.", "piezas"),
    ("doc5_incoherent_po_months", "global", "*", "12.0", "float", "DOC 5 — meses orden sin coherencia", "Cobertura en meses superior a este umbral marca una orden de compra como sin coherencia.", "meses"),
    ("doc5_casa_creata_ref_share", "global", "*", "0.70", "float", "DOC 5 — factor referencia Casa Creata vs Puerto Cancún", "Proporción de la venta de Puerto Cancún usada como referencia para Casa Creata (<12 meses de historia).", "factor"),
    ("doc5_kit_sabanas", "global", "*", "1", "int", "DOC 5 — kit por cama: sábanas", "Cantidad de juegos de sábanas protegidos por cada cama exhibida.", "piezas/cama"),
    ("doc5_kit_duvet_funda", "global", "*", "1", "int", "DOC 5 — kit por cama: funda de duvet", "Cantidad de fundas de duvet protegidas por cada cama exhibida.", "piezas/cama"),
    ("doc5_kit_relleno_duvet", "global", "*", "1", "int", "DOC 5 — kit por cama: relleno de duvet", "Cantidad de rellenos de duvet protegidos por cada cama exhibida.", "piezas/cama"),
    ("doc5_kit_cubrecama", "global", "*", "1", "int", "DOC 5 — kit por cama: cubrecama", "Cantidad de cubrecamas protegidos por cada cama exhibida.", "piezas/cama"),
    ("doc5_kit_almohada", "global", "*", "2", "int", "DOC 5 — kit por cama: almohadas", "Cantidad de almohadas protegidas por cada cama exhibida.", "piezas/cama"),
    ("doc5_kit_funda_almohada", "global", "*", "2", "int", "DOC 5 — kit por cama: fundas de almohada", "Cantidad de fundas de almohada protegidas por cada cama exhibida.", "piezas/cama"),
    ("doc5_fixed_display_categories", "global", "*", "lampara colgante,lámpara colgante", "str", "DOC 5 — categorías/tipos de display fijo en tienda", "Lista separada por comas de subtipos en tienda que se protegen como display fijo (en CEDIS sí se evalúan).", "lista"),
    ("doc5_model_sample_enabled", "global", "*", "0", "int", "DOC 5 — interruptor muestra mínima por modelo (APAGADO)", "Interruptor construido y apagado por defecto (0): si se enciende (1), conserva 1 muestra del modelo en tienda.", "0/1"),
    ("doc5_min_exhibition_piece_enabled", "global", "*", "0", "int", "DOC 5 — interruptor pieza mínima de exhibición (APAGADO)", "Interruptor construido y apagado por defecto (0): si se enciende (1), protege 1 pieza mínima de exhibición activa.", "0/1"),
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


def round_discount_to_multiple_of_5(
    val: float,
    *,
    step: int = 5,
    max_cap: Optional[float] = 60.0,
) -> float:
    """Redondea un descuento al múltiplo de 5 más cercano dentro de {0, 10..60}; en punto medio exacto (.5) sube (Sec. 6)."""
    if val is None:
        return 0.0
    d_val = Decimal(str(float(val)))
    if d_val <= Decimal("0"):
        return 0.0
    if d_val < Decimal("5"):
        return 0.0
    if d_val < Decimal("10"):
        return 10.0
    d_step = Decimal(str(max(1, int(step))))
    rounded = int((d_val / d_step).quantize(Decimal("1"), rounding=ROUND_HALF_UP)) * int(d_step)
    out = float(rounded)
    if max_cap is not None:
        out = min(out, float(max_cap))
    return out


def is_multiple_of_5(val: float, *, step: int = 5) -> bool:
    """Devuelve True si `val` es múltiplo exacto de `step` (por defecto 5)."""
    try:
        d_val = Decimal(str(float(val)))
        d_step = Decimal(str(max(1, int(step))))
        return (d_val % d_step) == Decimal("0")
    except Exception:
        return False


def is_store_warehouse_reliable(
    params: ParamResolver,
    store_code: Optional[str] = None,
) -> bool:
    """Lee el parámetro `store_warehouse_reliable_by_store` (Sec. 2). Valor inicial: False ('No')."""
    raw = params("store_warehouse_reliable_by_store")
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, dict):
        if store_code is None:
            return bool(raw) and all(bool(v) for v in raw.values())
        code_u = str(store_code).strip().upper()
        for k, v in raw.items():
            if str(k).strip().upper() == code_u:
                return bool(v)
    return False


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
